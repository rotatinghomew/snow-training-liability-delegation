"""训练队代表授权、承保与场馆接纳的业务推导引擎。

引擎只消费合作方来件（与 transcript 同一记录格式），不自行编造身份或保单事实。
所有区间均为含起点、不含终点（half-open）。调用 :func:`derive` 时可给定
``as_of`` 重放任一观测时刻的待办理 / 已接纳 / 现场待处置状态。
"""
from collections import defaultdict


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def overlaps(start_a, end_a, start_b, end_b):
    """两个半开区间是否相交。"""
    return start_a < end_b and start_b < end_a


def contains(start, end, point):
    """半开区间是否包含某时刻（不含终点）。"""
    return start <= point < end


def by_id(records):
    return {row["record_id"]: row for row in records}


def select_records(records, as_of):
    """截至某观测时刻可见的来件；as_of 为 None 时取全部。"""
    if as_of is None:
        return list(records)
    return [row for row in records if row["observed"] <= as_of]


# ---------------------------------------------------------------------------
# 事实归并：处理更正、撤保、重复业务流水
# ---------------------------------------------------------------------------

def _effective_authorities(records):
    """应用 authority-correction，返回各 authority 来件的有效视图。

    更正只收窄原始认定（区间 / 可转委范围），原始记录仍保留在来件流中。
    """
    rows = by_id(records)
    views = {}
    for row in records:
        if row["kind"] == "authority":
            payload = dict(row["payload"])
            payload["corrections"] = []
            views[row["record_id"]] = payload
    for row in records:
        if row["kind"] != "authority-correction":
            continue
        target_id = row["relates_to"][0]
        if target_id not in views:
            continue
        payload = views[target_id]
        correction = dict(row["payload"])
        correction["record_id"] = row["record_id"]
        payload["corrections"].append(correction)
        payload["from"] = max(payload["from"], correction["from"])
        payload["until"] = min(payload["until"], correction["until"])
        if "delegate_to" in correction:
            payload["delegate_to"] = list(correction["delegate_to"])
    return views


def _receipt_arrivals(records):
    """合并同一 facility_ref 的多份回执，得到实际到达的接纳事实。

    后到记录可以只补充实际收到时间（业务时刻 received_at 可能早于观测时刻）。
    unknown 表示来源尚不能确认，不构成接纳。
    """
    merged = {}
    for row in records:
        if row["kind"] != "receipt":
            continue
        payload = row["payload"]
        ref = payload["facility_ref"]
        item = merged.setdefault(ref, {
            "facility_ref": ref,
            "groups": list(payload.get("groups", [])),
            "state": payload.get("state"),
            "received_at": payload.get("received_at"),
            "observed_at": row["observed"],
            "records": [],
            "late_supplement": False,
        })
        item["records"].append(row["record_id"])
        item["groups"] = list(dict.fromkeys(item["groups"] + payload.get("groups", [])))
        if payload.get("state") != "unknown":
            item["state"] = payload["state"]
        if "received_at" in payload:
            item["received_at"] = payload["received_at"]
            item["late_supplement"] = row["observed"] > payload["received_at"]
        item["observed_at"] = max(item["observed_at"], row["observed"])
    arrivals = []
    for item in merged.values():
        item["confirmed"] = item["state"] == "accepted" and item["received_at"] is not None
        arrivals.append(item)
    return arrivals


def _policy_withdrawn_at(row, records_index):
    """返回保单被撤回的时刻；未撤回返回 None。"""
    moments = [
        other["payload"]["at"]
        for other in records_index.values()
        if other["kind"] == "withdraw" and row["record_id"] in other["relates_to"]
    ]
    return min(moments) if moments else None


def _policy_effective_for_window(policy_row, records_index, start, end):
    """保单在目标半开窗口内是否仍有效；撤回时刻落在窗口内即视为失效。"""
    payload = policy_row["payload"]
    if not overlaps(payload["from"], payload["until"], start, end):
        return False
    withdrawn = _policy_withdrawn_at(policy_row, records_index)
    if withdrawn is not None and withdrawn < end:
        return False
    return True


# ---------------------------------------------------------------------------
# 身份与授权核验
# ---------------------------------------------------------------------------

def _person_record(records, person_id):
    for row in records:
        if row["kind"] == "person" and row["payload"].get("person") == person_id:
            return row
    return None


def _org_authorities(authority_views, organisation):
    return [
        (record_id, payload)
        for record_id, payload in authority_views.items()
        if payload["organisation"] == organisation
    ]


def _identity_ok(records, person_id, moment):
    """独立核验的个人身份：签发的身份认定在该时刻未过期。"""
    row = _person_record(records, person_id)
    if row is None:
        return False, "person-unknown", f"没有 {person_id} 的独立身份认定"
    if moment >= row["payload"]["expires"]:
        return False, "person-expired", f"{person_id} 的身份认定已过期"
    return True, None, None


def _authority_applies(payload, moment, area, headcount):
    """单条组织认定在时刻/区域/人数上是否覆盖。"""
    if not contains(payload["from"], payload["until"], moment):
        return False, "authority-window", "组织认定不覆盖签认时刻"
    if area not in payload.get("areas", []):
        return False, "area-not-covered", f"组织认定不覆盖区域 {area}"
    if headcount > payload["limit"]:
        return False, "limit-exceeded", f"人数 {headcount} 超过责任上限 {payload['limit']}"
    return True, None, None


def _reachable_persons(authority_views, organisation):
    """BFS 求本组织具名人经转委可触及的所有个人及其转委路径。

    返回 {个人: 路径}，路径含起点具名人、不含本人；直接具名人路径为空。
    场馆不能从付款人或主教练身份反推，只认这里核验出的链。
    """
    direct_persons = sorted({
        payload.get("_direct_person")
        for _, payload in _org_authorities(authority_views, organisation)
        if payload.get("_direct_person")
    })
    paths = {person: [] for person in direct_persons}
    queue = list(direct_persons)
    seen = set(direct_persons)
    while queue:
        current = queue.pop(0)
        for _, payload in _org_authorities(authority_views, organisation):
            if payload.get("_direct_person") != current:
                continue
            for delegated in payload.get("delegate_to", []):
                if delegated in seen:
                    continue
                seen.add(delegated)
                paths[delegated] = paths[current] + [current]
                queue.append(delegated)
    return paths


def evaluate_authority(records, authority_views, organisation, person_id,
                       moment, area, headcount):
    """核验某个人能否在给定时刻代表组织就某区域/人数作有效承诺。"""
    identity_ok, code, message = _identity_ok(records, person_id, moment)
    if not identity_ok:
        return {"ok": False, "code": code, "message": message, "chain": []}
    paths = _reachable_persons(authority_views, organisation)
    if person_id not in paths:
        return {
            "ok": False, "code": "no-authority",
            "message": f"{person_id} 不在 {organisation} 的认定或可转委链上",
            "chain": [], "candidates": [],
        }
    candidates = []
    for record_id, payload in _org_authorities(authority_views, organisation):
        direct = payload.get("_direct_person")
        path = paths[person_id]
        # 该认定只有具名本人，或经其转委链到达签字人时才可用
        if not (person_id == direct or (path and path[0] == direct)):
            continue
        applies, apply_code, apply_message = _authority_applies(
            payload, moment, area, headcount)
        candidates.append({
            "authority": record_id,
            "applies": applies,
            "code": apply_code,
            "message": apply_message,
            "chain": [] if person_id == direct else path,
            "window": [payload["from"], payload["until"]],
            "delegate_to": list(payload.get("delegate_to", [])),
        })
    usable = [item for item in candidates if item["applies"]]
    if not usable:
        if not candidates:
            return {
                "ok": False, "code": "no-authority",
                "message": f"{person_id} 不在 {organisation} 的认定或可转委链上",
                "chain": [], "candidates": [],
            }
        first = candidates[0]
        return {
            "ok": False, "code": first["code"], "message": first["message"],
            "chain": first["chain"], "candidates": candidates,
        }
    chosen = usable[0]
    return {
        "ok": True, "code": None, "message": None,
        "chain": chosen["chain"], "authority": chosen["authority"],
        "candidates": candidates,
    }


# ---------------------------------------------------------------------------
# 承保核验
# ---------------------------------------------------------------------------

def policies_for_group(records, group_id):
    return [
        row for row in records
        if row["kind"] == "policy" and group_id in row["payload"].get("allowed_groups", [])
    ]


def _common_areas(records, records_index, group_row):
    plan_id = next((ref for ref in group_row["relates_to"]
                    if records_index.get(ref, {}).get("kind") == "plan"), None)
    if not plan_id:
        return []
    return list(records_index[plan_id]["payload"].get("common", []))


def evaluate_cover(records, records_index, group_row, moment=None,
                   area_override=None, headcount_override=None):
    """核验某小队（或其改约方案）在适用时段的承保。"""
    payload = group_row["payload"]
    start = payload["from"] if moment is None else moment
    end = payload["until"]
    area = area_override or payload["area"]
    headcount = headcount_override or payload["headcount"]
    common_areas = []
    plan_id = next((ref for ref in group_row["relates_to"]
                    if records_index.get(ref, {}).get("kind") == "plan"), None)
    if plan_id:
        common_areas = list(records_index[plan_id]["payload"].get("common", []))
    wanted = [area] + [a for a in common_areas if a != area]

    result = {
        "ok": False, "policies": [], "area": area, "headcount": headcount,
        "window": [start, end],
    }
    check_moment = start
    covering = []
    for policy_row in policies_for_group(records, group_row["record_id"]):
        p = policy_row["payload"]
        withdrawn = _policy_withdrawn_at(policy_row, records_index)
        effective_end = min(p["until"], withdrawn) if withdrawn is not None else p["until"]
        covers_window = overlaps(p["from"], effective_end, start, end)
        covers_areas = all(a in p.get("coverage", []) for a in wanted)
        in_window = _policy_effective_for_window(
            policy_row, records_index, start, end) and contains(
            p["from"], p["until"], check_moment)
        entry = {
            "policy": p["policy"], "record_id": policy_row["record_id"],
            "window": [p["from"], p["until"]],
            "effective_until": effective_end,
            "withdrawn_at": withdrawn,
            "covers_window": covers_window,
            "covers_areas": covers_areas,
            "covers_at_moment": in_window,
            "coverage": list(p.get("coverage", [])),
            "shared_headcount": p["shared_headcount"],
        }
        result["policies"].append(entry)
        if covers_window and covers_areas and in_window:
            covering.append((policy_row, entry))
    if not covering:
        result["code"] = "cover-missing"
        result["message"] = "没有覆盖该时段、活动类别（含共用区域）的有效保单"
        return result
    result["ok"] = True
    result["policy_choices"] = [entry["record_id"] for _, entry in covering]
    return result


# ---------------------------------------------------------------------------
# 共享额度时间线
# ---------------------------------------------------------------------------

def capacity_segments(records, records_index, policy_row, allocations,
                      window=None):
    """按保单的共享额度时间窗切片，逐段核对已接纳/预留/待办理人数。

    allocations: [{"group", "headcount", "window": [from, until], "state"}]
    同一份保单在重叠时段共享责任上限；接纳一个小队会改变相邻时段余量。
    """
    payload = policy_row["payload"]
    cap = payload["shared_headcount"]
    base_start, base_end = window or (payload["from"], payload["until"])
    cuts = {base_start, base_end}
    relevant = []
    for item in allocations:
        start, end = item["window"]
        start = max(start, base_start)
        end = min(end, base_end)
        if start >= end:
            continue
        piece = dict(item)
        piece["window"] = [start, end]
        relevant.append(piece)
        cuts.add(start)
        cuts.add(end)
    timeline = []
    for left, right in zip(sorted(cuts), sorted(cuts)[1:]):
        if left < base_start or right > base_end or left >= right:
            continue
        active = [item for item in relevant
                  if overlaps(item["window"][0], item["window"][1], left, right)]
        # 待办理小队同样占住共享额度时间窗，避免两支队各拿一份局部有效接纳；
        # committed 单独保留，用于区分已接纳余量与待办理占用。
        committed = sum(item["headcount"] for item in active
                        if item["state"] in ("accepted", "reserved"))
        pending = sum(item["headcount"] for item in active
                      if item["state"] == "pending")
        timeline.append({
            "window": [left, right],
            "cap": cap,
            "used": committed,
            "pending": pending,
            "remaining": cap - committed,
            "committed_total": committed + pending,
            "over_cap": committed + pending > cap,
            "fits_pending": committed + pending <= cap,
            "allocations": [
                {"group": item["group"], "headcount": item["headcount"],
                 "state": item["state"]}
                for item in active
            ],
        })
    return timeline


# ---------------------------------------------------------------------------
# 小队级综合评估
# ---------------------------------------------------------------------------

def _find_commitment(records, group_id):
    for row in records:
        if row["kind"] == "commitment" and group_id in row["relates_to"]:
            return row
    return None


def _arrival_for_group(arrivals, group_id):
    for arrival in arrivals:
        if group_id in arrival["groups"]:
            return arrival
    return None


def _is_stale_commitment(commitment_row, group_row, records_index):
    """旧签认是否沿用了未覆盖新安排的安排（换教练 / 提高人数触发更正）。"""
    payload = commitment_row["payload"]
    if payload.get("headcount", 0) < group_row["payload"]["headcount"]:
        return True, "stale-headcount", "小队人数已提高，旧签认未覆盖新人数"
    return False, None, None


def evaluate_group(records, records_index, authority_views, arrivals, group_row):
    """对一支小队做完整评估：承诺、授权、承保、接纳、容量。"""
    group_id = group_row["record_id"]
    payload = group_row["payload"]
    commitment = _find_commitment(records, group_id)
    arrival = _arrival_for_group(arrivals, group_id)
    gaps = []
    commitment_view = None
    authority_view = None
    cover_view = evaluate_cover(records, records_index, group_row)

    if commitment is None:
        gaps.append({"code": "commitment-missing",
                     "message": "缺少具名代表的签认"})
    else:
        c_payload = commitment["payload"]
        sign_moment = commitment["observed"]
        stale, stale_code, stale_message = _is_stale_commitment(
            commitment, group_row, records_index)
        authority_view = evaluate_authority(
            records, authority_views, c_payload["responsible_org"],
            c_payload["person"], sign_moment, payload["area"],
            payload["headcount"])
        commitment_view = {
            "record_id": commitment["record_id"],
            "person": c_payload["person"],
            "responsible_org": c_payload["responsible_org"],
            "headcount": c_payload["headcount"],
            "version": c_payload.get("version"),
            "observed": sign_moment,
            "stale": stale,
        }
        if stale:
            gaps.append({"code": stale_code, "message": stale_message})
        if not authority_view["ok"]:
            gaps.append({"code": authority_view["code"],
                         "message": authority_view["message"],
                         "authority": authority_view.get("candidates", [])})
        if c_payload.get("headcount", 0) < payload["headcount"]:
            gaps.append({"code": "commitment-headcount",
                         "message": "签认人数少于小队登记人数"})

    if not cover_view["ok"]:
        gaps.append({"code": cover_view["code"], "message": cover_view["message"]})

    # 已接纳后的撤保：检查该入场实际使用的责任凭证是否仍有效，
    # 保单名单里的静态允许关系不等于现场仍有有效承保。
    admission_cover = None
    if arrival is not None and arrival["confirmed"]:
        receipt_policy_refs = [
            ref for receipt_id in arrival["records"]
            for ref in records_index[receipt_id]["relates_to"]
            if records_index.get(ref, {}).get("kind") == "policy"
        ]
        used_policies = [records_index[ref] for ref in receipt_policy_refs]
        seen_policies = set()
        used_policies = [
            row for row in used_policies
            if not (row["record_id"] in seen_policies
                    or seen_policies.add(row["record_id"]))]
        wanted_areas = [payload["area"]] + _common_areas(
            records, records_index, group_row)
        effective_now = [
            row for row in policies_for_group(records, group_id)
            if _policy_effective_for_window(
                row, records_index, payload["from"], payload["until"])
            and all(area in row["payload"].get("coverage", [])
                    for area in wanted_areas)
        ]
        withdrawn_used = [
            row["payload"]["policy"] for row in used_policies
            if _policy_withdrawn_at(row, records_index) is not None]
        admission_cover = {
            "used_policies": [row["record_id"] for row in used_policies],
            "withdrawn_used": withdrawn_used,
            "effective_policies": [row["record_id"] for row in effective_now],
        }
        if withdrawn_used and not effective_now:
            gaps.append({
                "code": "cover-missing",
                "message": f"入场使用的承保 {withdrawn_used} 已撤回，"
                           f"且无其他有效保单承接，现场待处置并预留额度",
            })

    receipt_view = None
    if arrival is not None:
        receipt_view = {
            "facility_ref": arrival["facility_ref"],
            "confirmed": arrival["confirmed"],
            "state": arrival["state"],
            "received_at": arrival["received_at"],
            "observed_at": arrival["observed_at"],
            "late_supplement": arrival["late_supplement"],
            "records": arrival["records"],
        }

    # 状态归类：现场需处理 / 已接纳仍有效 / 待办理
    onsite = False
    onsite_reasons = []
    if receipt_view and receipt_view["confirmed"]:
        if any(g["code"] in ("no-authority", "authority-window",
                             "person-expired", "person-unknown") for g in gaps):
            onsite = True
            onsite_reasons.append("签认时根本没有授权：在场人员由值班主管接收待处置")
        if any(g["code"] == "cover-missing" for g in gaps):
            onsite = True
            onsite_reasons.append("承保撤回后该入场缺少有效责任凭证")

    if onsite:
        bucket = "onsite"
    elif receipt_view and receipt_view["confirmed"] and not gaps:
        bucket = "accepted"
    else:
        bucket = "pending"

    return {
        "group": group_id,
        "team": payload["team"],
        "area": payload["area"],
        "headcount": payload["headcount"],
        "window": [payload["from"], payload["until"]],
        "bucket": bucket,
        "onsite_reasons": onsite_reasons,
        "gaps": gaps,
        "admissible": not gaps and (receipt_view is None or receipt_view["confirmed"]),
        "commitment": commitment_view,
        "authority": authority_view,
        "cover": cover_view,
        "admission_cover": admission_cover,
        "receipt": receipt_view,
    }


# ---------------------------------------------------------------------------
# 预留与容量：撤保后的额度留待查明
# ---------------------------------------------------------------------------

def build_allocations(records, records_index, arrivals, group_evals):
    """按保单构造占用项；撤保导致去向待查明的接纳先占住承保人数。

    - 已接纳且保单仍有效：accepted
    - 已接纳但原保单被撤回：在仍有效的其他保单上建立 reserved 预留，
      留待查明实际入场；没有可承接保单时保留在原保单上标记预留
    - 尚未接纳：pending（不预占接纳额度，只在容量时间线中并列展示）
    """
    allocations = defaultdict(list)
    for evaluation in group_evals:
        group_id = evaluation["group"]
        group_row = records_index[group_id]
        headcount = group_row["payload"]["headcount"]
        window = [group_row["payload"]["from"], group_row["payload"]["until"]]
        confirmed = bool(evaluation["receipt"]
                         and evaluation["receipt"]["confirmed"])
        allowed = policies_for_group(records, group_id)
        active = [row for row in allowed
                  if _policy_withdrawn_at(row, records_index) is None]
        withdrawn_rows = [row for row in allowed
                          if _policy_withdrawn_at(row, records_index) is not None]
        if not confirmed:
            for policy_row in allowed:
                allocations[policy_row["record_id"]].append(
                    {"group": group_id, "headcount": headcount,
                     "window": window, "state": "pending"})
            continue
        # 已接纳：有效保单承接占用；若发生过撤保，按预留处理待查明
        for policy_row in active:
            allocations[policy_row["record_id"]].append({
                "group": group_id, "headcount": headcount,
                "window": window,
                "state": "reserved" if withdrawn_rows else "accepted",
                "reason": "原承保撤回，额度留待查明实际入场"
                if withdrawn_rows else None,
            })
        # 没有有效保单承接时，仍在撤回保单上占住额度，等待查明与补保
        if not active:
            for policy_row in withdrawn_rows:
                allocations[policy_row["record_id"]].append({
                    "group": group_id, "headcount": headcount,
                    "window": window, "state": "reserved",
                    "reason": "承保撤回且暂无补保，额度留待查明实际入场",
                })
    return allocations


def evaluate_rebook_option(records, records_index, authority_views,
                           group_row, option, headcount):
    """评估一个改约时段是否可办，返回容量余量与缺项。"""
    area = option.get("area", group_row["payload"]["area"])
    start, end = option["from"], option["until"]
    gaps = []
    # 承保核验（含共用区域）
    cover = evaluate_cover(records, records_index, group_row,
                           moment=start, area_override=area,
                           headcount_override=headcount)
    # 修正窗口为改约窗口
    cover["window"] = [start, end]
    if not cover["ok"]:
        gaps.append({"code": cover["code"], "message": cover["message"]})
    # 授权核验：改约仍需组织对新时段的有效授权
    commitment = _find_commitment(records, group_row["record_id"])
    if commitment is None:
        gaps.append({"code": "commitment-missing",
                     "message": "缺少具名代表的签认，无法改约"})
    else:
        c_payload = commitment["payload"]
        auth = evaluate_authority(
            records, authority_views, c_payload["responsible_org"],
            c_payload["person"], start, area, headcount)
        if not auth["ok"]:
            gaps.append({"code": auth["code"], "message": auth["message"]})
    # 容量在 derive 层补充（需要全量 allocations）
    return {
        "window": [start, end], "area": area, "headcount": headcount,
        "gaps": gaps, "cover": cover,
        "capacity": None,
    }


# ---------------------------------------------------------------------------
# 主推导入口
# ---------------------------------------------------------------------------

def derive(records, as_of=None):
    """从来件流推导完整业务视图。"""
    visible = select_records(records, as_of)
    records_index = by_id(visible)

    plans = [row for row in visible if row["kind"] == "plan"]
    persons = [row for row in visible if row["kind"] == "person"]
    groups = [row for row in visible if row["kind"] == "group"]
    policies = [row for row in visible if row["kind"] == "policy"]
    commitments = [row for row in visible if row["kind"] == "commitment"]
    proposals = [row for row in visible if row["kind"] == "proposal"]
    slot_offers = [row for row in visible if row["kind"] == "slot-offer"]
    corrections = [row for row in visible if row["kind"] == "authority-correction"]
    withdrawals = [row for row in visible if row["kind"] == "withdraw"]

    authority_views = _effective_authorities(visible)
    # 为每条认定补上直接具名人（来自关联 person 认定）
    for row in visible:
        if row["kind"] != "authority":
            continue
        person_ref = next((ref for ref in row["relates_to"]
                           if records_index.get(ref, {}).get("kind") == "person"),
                          None)
        if person_ref:
            authority_views[row["record_id"]]["_direct_person"] = \
                records_index[person_ref]["payload"]["person"]

    arrivals = _receipt_arrivals(visible)
    group_evals = [
        evaluate_group(visible, records_index, authority_views, arrivals, row)
        for row in groups
    ]
    allocations = build_allocations(visible, records_index, arrivals, group_evals)

    # 逐保单容量时间线
    capacity = {}
    for policy_row in policies:
        policy_id = policy_row["record_id"]
        timeline = capacity_segments(
            visible, records_index, policy_row,
            allocations.get(policy_id, []))
        withdrawn = _policy_withdrawn_at(policy_row, records_index)
        capacity[policy_id] = {
            "policy": policy_row["payload"]["policy"],
            "shared_headcount": policy_row["payload"]["shared_headcount"],
            "window": [policy_row["payload"]["from"],
                       policy_row["payload"]["until"]],
            "withdrawn_at": withdrawn,
            "segments": timeline,
            "over_cap_windows": [seg["window"] for seg in timeline if seg["over_cap"]],
        }

    # 把容量结论回写到小队评估
    for evaluation in group_evals:
        group_id = evaluation["group"]
        group_capacity = []
        for policy_row in policies_for_group(visible, group_id):
            for seg in capacity[policy_row["record_id"]]["segments"]:
                if any(a["group"] == group_id for a in seg["allocations"]):
                    group_capacity.append({
                        "policy": policy_row["record_id"],
                        "window": seg["window"],
                        "remaining": seg["remaining"],
                        "over_cap": seg["over_cap"],
                    })
        evaluation["capacity"] = group_capacity
        # 超额是保单层面的共享额度警告，独立呈现；不改变该小队自身的接纳有效性
        evaluation["capacity_warnings"] = [
            {"code": "shared-cap-exceeded",
             "policy": item["policy"], "window": item["window"],
             "message": f"保单 {item['policy']} 在 {item['window']} 时段"
                        f"共享责任总额已超出，可改约或办理补保"}
            for item in group_capacity if item["over_cap"]
        ]

    # 改约建议：场馆依据开放时段、已有承诺和保险余量提示可办改约
    rebook = []
    for offer in slot_offers:
        target_group = next((ref for ref in offer["relates_to"]
                             if records_index.get(ref, {}).get("kind") == "group"),
                            None)
        group_row = records_index.get(target_group)
        if group_row is None:
            continue
        proposal = next((row for row in proposals
                         if target_group in row["relates_to"]), None)
        headcount = (proposal["payload"]["headcount"] if proposal
                     else group_row["payload"]["headcount"])
        options = []
        for option in offer["payload"]["options"]:
            option_view = evaluate_rebook_option(
                visible, records_index, authority_views,
                group_row, option, headcount)
            # 用相关保单的时间线验证容量；本队旧占用先剔除，避免与试算重复计数
            cap_findings = []
            candidate_policies = [
                row for row in policies_for_group(visible, target_group)
                if _policy_withdrawn_at(row, records_index) is None]
            for policy_row in candidate_policies:
                # 剔除本队旧占用（含撤保后待查明的预留），只留其他队的占用
                baseline = [
                    item for item in allocations.get(policy_row["record_id"], [])
                    if item["group"] != target_group
                ]
                trial = baseline + [{
                    "group": target_group, "headcount": headcount,
                    "window": [option["from"], option["until"]],
                    "state": "pending",
                }]
                timeline = capacity_segments(
                    visible, records_index, policy_row, trial,
                    window=(option["from"], option["until"]))
                for seg in timeline:
                    present = any(a["group"] == target_group
                                  for a in seg["allocations"])
                    # seg 已包含本队 pending 试算项；other_used 只统计其他队
                    other_used = seg["committed_total"] - (
                        headcount if present else 0)
                    cap_findings.append({
                        "policy": policy_row["record_id"],
                        "window": seg["window"],
                        "cap": seg["cap"],
                        "other_used": other_used,
                        "remaining_after": seg["cap"] - other_used - headcount,
                        "fits": not seg["over_cap"],
                    })
            option_view["capacity"] = cap_findings
            infeasible = [f for f in cap_findings if not f["fits"]]
            if infeasible:
                option_view["gaps"].append({
                    "code": "shared-cap-exceeded",
                    "message": "改约时段共享额度不足，可办理补保或改选其他时段",
                })
            option_view["feasible"] = not option_view["gaps"]
            options.append(option_view)
        rebook.append({
            "offer": offer["record_id"],
            "group": target_group,
            "area": offer["payload"]["area"],
            "options": options,
        })

    # 共用区域联合确认：证据不足时不得拆成几个小队绕开
    shared_confirmation = []
    for plan in plans:
        plan_groups = [row for row in groups
                       if plan["record_id"] in row["relates_to"]]
        for area in plan["payload"].get("common", []):
            participants = []
            blocked = False
            for group_row in plan_groups:
                if not overlaps(group_row["payload"]["from"],
                                group_row["payload"]["until"],
                                plan["payload"]["from"], plan["payload"]["until"]):
                    continue
                evaluation = next(e for e in group_evals
                                  if e["group"] == group_row["record_id"])
                area_gap = any(
                    g["code"] in ("no-authority", "authority-window",
                                  "cover-missing", "commitment-missing")
                    for g in evaluation["gaps"])
                participants.append({
                    "group": group_row["record_id"],
                    "evidence_complete": not area_gap,
                })
                blocked = blocked or area_gap
            shared_confirmation.append({
                "plan": plan["record_id"], "area": area,
                "participants": participants,
                "jointly_confirmed": bool(participants) and not blocked,
                "note": "共用部分证据不足，不得拆成小队分别接纳绕开共同确认"
                if blocked else "共用区域各方证据齐备，可共同确认",
            })

    buckets = defaultdict(list)
    for evaluation in group_evals:
        buckets[evaluation["bucket"]].append(evaluation["group"])

    return {
        "as_of": max((row["observed"] for row in visible), default=0),
        "plans": plans,
        "persons": persons,
        "authorities": [
            {"record_id": record_id,
             "organisation": payload["organisation"],
             "direct_person": payload.get("_direct_person"),
             "areas": list(payload.get("areas", [])),
             "limit": payload["limit"],
             "window": [payload["from"], payload["until"]],
             "delegate_to": list(payload.get("delegate_to", [])),
             "corrections": payload.get("corrections", [])}
            for record_id, payload in sorted(authority_views.items())
        ],
        "groups": group_evals,
        "policies": policies,
        "commitments": commitments,
        "receipts": arrivals,
        "corrections": corrections,
        "withdrawals": withdrawals,
        "proposals": proposals,
        "capacity": capacity,
        "rebook": rebook,
        "shared_confirmation": shared_confirmation,
        "buckets": {
            "pending": sorted(buckets["pending"]),
            "accepted": sorted(buckets["accepted"]),
            "onsite": sorted(buckets["onsite"]),
        },
    }
