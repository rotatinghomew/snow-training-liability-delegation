"""业务规则测试：身份授权、承保、共享额度、接纳状态与角色入口。"""
import json
import threading
import unittest
import urllib.request
from urllib.error import HTTPError

from desk import engine
from desk.app import Desk, make_handler
from http.server import ThreadingHTTPServer
from transcript import load


def records_from(sample):
    """从精简的 (kind, payload, relates) 三元组构造标准来件。"""
    rows = []
    for index, (kind, payload, relates) in enumerate(sample):
        rows.append({
            "observed": index, "source": _SOURCE[kind], "kind": kind,
            "record_id": payload.pop("id", f"r{index}"),
            "relates_to": relates, "payload": payload,
        })
    return rows


_SOURCE = {
    "plan": "operators", "group": "operators", "receipt": "operators",
    "proposal": "operators", "slot-offer": "operators",
    "person": "teams", "authority": "teams", "authority-correction": "teams",
    "policy": "cover", "withdraw": "cover", "commitment": "club",
}


def base_world():
    """最小可用场景：一个计划、两个组织、两名具名人与一份共享保单。"""
    return records_from([
        ("plan", {"id": "plan-1", "activity": "a", "common": ["warmup"],
                  "independent": ["lane-a"], "from": 0, "until": 200}, []),
        ("person", {"id": "human-1", "issuer": "OrgA", "sub": "s1",
                    "person": "p-one", "expires": 300}, []),
        ("person", {"id": "human-2", "issuer": "OrgB", "sub": "s2",
                    "person": "p-two", "expires": 300}, []),
        ("authority", {"id": "auth-a", "organisation": "OrgA",
                       "delegate_to": ["p-two"], "areas": ["lane-a", "warmup"],
                       "limit": 10, "from": 0, "until": 200}, ["human-1", "plan-1"]),
        ("authority", {"id": "auth-b", "organisation": "OrgB",
                       "delegate_to": [], "areas": ["lane-a", "warmup"],
                       "limit": 10, "from": 0, "until": 200}, ["human-2", "plan-1"]),
        ("group", {"id": "g1", "team": "OrgA", "area": "lane-a",
                   "headcount": 6, "from": 20, "until": 80}, ["plan-1"]),
        ("policy", {"id": "pol-1", "policy": "P1", "allowed_groups": ["g1"],
                    "shared_headcount": 8, "from": 0, "until": 200,
                    "coverage": ["lane-a", "warmup"]},
         ["plan-1", "g1"]),
    ])


def commitment(world, person, org, headcount, group_id="g1",
               authority_id="auth-a", moment=None):
    moment = len(world) if moment is None else moment
    world.append({
        "observed": moment, "source": "club", "kind": "commitment",
        "record_id": f"c-{len(world)}",
        "relates_to": [group_id, authority_id, "pol-1"],
        "payload": {"person": person, "responsible_org": org,
                    "headcount": headcount, "version": 1},
    })


class IdentityAndAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.world = base_world()
        self.index = engine.by_id(self.world)
        self.views = engine._effective_authorities(self.world)
        for row in self.world:
            if row["kind"] != "authority":
                continue
            person_ref = next(ref for ref in row["relates_to"]
                              if self.index[ref]["kind"] == "person")
            self.views[row["record_id"]]["_direct_person"] = \
                self.index[person_ref]["payload"]["person"]

    def test_direct_named_person_can_sign(self):
        result = engine.evaluate_authority(
            self.world, self.views, "OrgA", "p-one", 30, "lane-a", 6)
        self.assertTrue(result["ok"])
        self.assertEqual(result["authority"], "auth-a")
        self.assertEqual(result["chain"], [])

    def test_delegated_person_inherits_chain(self):
        result = engine.evaluate_authority(
            self.world, self.views, "OrgA", "p-two", 30, "lane-a", 6)
        self.assertTrue(result["ok"])
        self.assertEqual(result["chain"], ["p-one"])

    def test_unknown_person_rejected(self):
        result = engine.evaluate_authority(
            self.world, self.views, "OrgA", "p-stranger", 30, "lane-a", 6)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "person-unknown")

    def test_cannot_infer_representation_from_coach_role(self):
        # 主教练身份不反推代表权：OrgC 有自己的具名人，从未授权给 p-one
        world = base_world()
        world.append({
            "observed": 90, "source": "teams", "kind": "person",
            "record_id": "human-3", "relates_to": [],
            "payload": {"issuer": "OrgC", "sub": "s3",
                        "person": "p-three", "expires": 300}})
        world.append({
            "observed": 91, "source": "teams", "kind": "authority",
            "record_id": "auth-c", "relates_to": ["human-3", "plan-1"],
            "payload": {"organisation": "OrgC", "delegate_to": [],
                        "areas": ["lane-a", "warmup"], "limit": 5,
                        "from": 0, "until": 200}})
        index = engine.by_id(world)
        views = engine._effective_authorities(world)
        for row in world:
            if row["kind"] != "authority":
                continue
            person_ref = next((ref for ref in row["relates_to"]
                               if index.get(ref, {}).get("kind") == "person"),
                              None)
            if person_ref:
                views[row["record_id"]]["_direct_person"] = \
                    index[person_ref]["payload"]["person"]
        result = engine.evaluate_authority(
            world, views, "OrgC", "p-one", 30, "lane-a", 4)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "no-authority")
        # OrgC 自己的具名人可以签
        own = engine.evaluate_authority(
            world, views, "OrgC", "p-three", 30, "lane-a", 4)
        self.assertTrue(own["ok"])

    def test_area_headcount_and_window_limits(self):
        blocked_area = engine.evaluate_authority(
            self.world, self.views, "OrgA", "p-one", 30, "lane-b", 6)
        self.assertEqual(blocked_area["code"], "area-not-covered")
        blocked_limit = engine.evaluate_authority(
            self.world, self.views, "OrgA", "p-one", 30, "lane-a", 11)
        self.assertEqual(blocked_limit["code"], "limit-exceeded")
        blocked_window = engine.evaluate_authority(
            self.world, self.views, "OrgA", "p-one", 200, "lane-a", 6)
        self.assertEqual(blocked_window["code"], "authority-window")

    def test_expired_identity_rejected(self):
        result = engine.evaluate_authority(
            self.world, self.views, "OrgA", "p-one", 300, "lane-a", 6)
        self.assertEqual(result["code"], "person-expired")

    def test_authority_correction_narrows_window_and_delegation(self):
        self.world.append({
            "observed": 40, "source": "teams",
            "kind": "authority-correction", "record_id": "fix-a",
            "relates_to": ["auth-a"],
            "payload": {"from": 50, "until": 120,
                        "delegate_to": [], "reason": "原委托未批准"}})
        views = engine._effective_authorities(self.world)
        for row in self.world:
            if row["kind"] != "authority":
                continue
            person_ref = next(ref for ref in row["relates_to"]
                              if self.index[ref]["kind"] == "person")
            views[row["record_id"]]["_direct_person"] = \
                self.index[person_ref]["payload"]["person"]
        # 更正后转委被收回
        delegated = engine.evaluate_authority(
            self.world, views, "OrgA", "p-two", 60, "lane-a", 6)
        self.assertFalse(delegated["ok"])
        # 窗口被收窄
        early = engine.evaluate_authority(
            self.world, views, "OrgA", "p-one", 30, "lane-a", 6)
        self.assertEqual(early["code"], "authority-window")
        inside = engine.evaluate_authority(
            self.world, views, "OrgA", "p-one", 60, "lane-a", 6)
        self.assertTrue(inside["ok"])


class SampleDataTests(unittest.TestCase):
    def setUp(self):
        _, self.records = load()
        self.view = engine.derive(self.records)

    def test_three_buckets_match_narrative(self):
        self.assertEqual(self.view["buckets"],
                         {"pending": ["group-c"], "accepted": ["group-a"],
                          "onsite": ["group-b"]})

    def test_group_a_accepted_with_valid_delegated_signature(self):
        group_a = next(g for g in self.view["groups"] if g["group"] == "group-a")
        self.assertEqual(group_a["bucket"], "accepted")
        self.assertEqual(group_a["commitment"]["person"], "p-kai")
        self.assertTrue(group_a["authority"]["ok"])
        self.assertTrue(group_a["receipt"]["confirmed"])

    def test_group_b_onsite_after_correction_but_history_kept(self):
        group_b = next(g for g in self.view["groups"] if g["group"] == "group-b")
        self.assertEqual(group_b["bucket"], "onsite")
        self.assertTrue(any(g["code"] == "no-authority" for g in group_b["gaps"]))
        # 原签认记录仍保留
        self.assertEqual(group_b["commitment"]["record_id"], "b-agree")
        self.assertTrue(any("值班主管" in reason
                            for reason in group_b["onsite_reasons"]))
        # 两份回执合并为同一接纳，后到的补充实际收到时间
        receipt = group_b["receipt"]
        self.assertEqual(receipt["records"], ["accept-b-q", "accept-b-late"])
        self.assertEqual(receipt["received_at"], 107)
        self.assertTrue(receipt["late_supplement"])

    def test_withdrawn_policy_reserves_headcount_pending_verification(self):
        q50 = self.view["capacity"]["joint-policy"]
        over = q50["over_cap_windows"]
        self.assertEqual(over, [[108, 160]])
        segment = next(s for s in q50["segments"] if s["window"] == [108, 160])
        reserved = [a for a in segment["allocations"] if a["state"] == "reserved"]
        self.assertEqual([(a["group"], a["headcount"]) for a in reserved],
                         [("group-b", 7)])
        # 撤回的 Q-51 不再重复计数
        q51 = self.view["capacity"]["b-endorse"]
        self.assertTrue(all(s["used"] == 0 for s in q51["segments"]))

    def test_pending_group_c_remains_admissible(self):
        group_c = next(g for g in self.view["groups"] if g["group"] == "group-c")
        self.assertEqual(group_c["bucket"], "pending")
        self.assertEqual(group_c["gaps"], [])
        self.assertTrue(group_c["admissible"])

    def test_shared_warmup_blocks_when_evidence_incomplete(self):
        warmup = next(s for s in self.view["shared_confirmation"]
                      if s["area"] == "warmup")
        self.assertFalse(warmup["jointly_confirmed"])
        status = {p["group"]: p["evidence_complete"]
                  for p in warmup["participants"]}
        self.assertEqual(status,
                         {"group-a": True, "group-b": False, "group-c": True})

    def test_rebook_options_report_capacity_and_authority_gap(self):
        offer = self.view["rebook"][0]
        self.assertEqual(offer["group"], "group-b")
        by_window = {tuple(o["window"]): o for o in offer["options"]}
        early = by_window[(150, 173)]
        late = by_window[(170, 178)]
        # 两个时段都缺 TownYouth 授权
        self.assertFalse(early["feasible"])
        self.assertFalse(late["feasible"])
        self.assertTrue(any(g["code"] == "no-authority" for g in early["gaps"]))
        # 容量本身可办（撤回保单不再参与试算，余量为非负）
        self.assertTrue(all(f["fits"] for f in early["capacity"]))
        self.assertTrue(all(f["other_used"] >= 0 for f in early["capacity"]))

    def test_unknown_receipt_is_not_treated_as_arrival(self):
        view_106 = engine.derive(self.records, as_of=106)
        group_b = next(g for g in view_106["groups"] if g["group"] == "group-b")
        self.assertEqual(group_b["bucket"], "pending")
        self.assertFalse(group_b["receipt"]["confirmed"])

    def test_late_arrival_then_withdraw_and_correction_replay(self):
        for moment, expected_b in (
                (106, "pending"), (110, "pending"), (112, "pending"),
                (117, "onsite")):
            view = engine.derive(self.records, as_of=moment)
            group_b = next(g for g in view["groups"]
                           if g["group"] == "group-b")
            self.assertEqual(group_b["bucket"], expected_b,
                             msg=f"at {moment}")

    def test_each_organisation_needs_independent_authority(self):
        # b-agree 中 p-kai 代表 TownYouth，但更正后该组织从未授权给 p-kai
        group_b = next(g for g in self.view["groups"] if g["group"] == "group-b")
        self.assertEqual(group_b["authority"]["code"], "no-authority")
        # 同一人代表 WinterClub 的承诺仍然独立有效
        group_a = next(g for g in self.view["groups"] if g["group"] == "group-a")
        self.assertTrue(group_a["authority"]["ok"])


class StaleCommitmentTests(unittest.TestCase):
    def test_headcount_increase_stales_old_commitment(self):
        world = base_world()
        commitment(world, "p-one", "OrgA", 4)  # 旧签认只覆盖 4 人
        # 小队人数提高到 9
        world.append({
            "observed": 20, "source": "operators", "kind": "group",
            "record_id": "g2", "relates_to": ["plan-1"],
            "payload": {"team": "OrgA", "area": "lane-a",
                        "headcount": 9, "from": 20, "until": 80}})
        view = engine.derive(world)
        g1 = next(g for g in view["groups"] if g["group"] == "g1")
        self.assertTrue(any(g["code"] == "stale-headcount" for g in g1["gaps"]))


class HandoverTests(unittest.TestCase):
    def test_new_representative_serves_pending_team_admission_kept(self):
        world = base_world()
        commitment(world, "p-one", "OrgA", 6)
        world.append({
            "observed": 30, "source": "operators", "kind": "receipt",
            "record_id": "rc1", "relates_to": ["c-7", "pol-1"],
            "payload": {"facility_ref": "F1", "state": "accepted",
                        "received_at": 30, "groups": ["g1"]}})
        world.append({
            "observed": 31, "source": "operators", "kind": "group",
            "record_id": "g2", "relates_to": ["plan-1"],
            "payload": {"team": "OrgA", "area": "lane-a",
                        "headcount": 3, "from": 100, "until": 140}})
        policy = next(r for r in world if r["record_id"] == "pol-1")
        policy["payload"]["allowed_groups"].append("g2")
        policy["relates_to"].append("g2")
        # 转委链上的新代表为未接纳小队签认
        world.append({
            "observed": 40, "source": "club", "kind": "commitment",
            "record_id": "c-new", "relates_to": ["g2", "auth-a", "pol-1"],
            "payload": {"person": "p-two", "responsible_org": "OrgA",
                        "headcount": 3, "version": 1}})
        view = engine.derive(world)
        g1 = next(g for g in view["groups"] if g["group"] == "g1")
        g2 = next(g for g in view["groups"] if g["group"] == "g2")
        # 已接纳队伍继续有效；新队伍凭转委链签认可受理
        self.assertEqual(g1["bucket"], "accepted")
        self.assertEqual(g2["bucket"], "pending")
        self.assertEqual(g2["gaps"], [])
        self.assertEqual(g2["authority"]["chain"], ["p-one"])

    def test_multi_org_commitment_requires_independent_authority_each(self):
        # 同一具名人可代表两个组织的前提是两边各自存在有效认定/转委
        world = base_world()
        index = engine.by_id(world)
        # OrgB 把 p-one 加入转委链
        auth_b = next(r for r in world if r["record_id"] == "auth-b")
        auth_b["payload"]["delegate_to"] = ["p-one"]
        views = engine._effective_authorities(world)
        for row in world:
            if row["kind"] != "authority":
                continue
            person_ref = next(ref for ref in row["relates_to"]
                              if index[ref]["kind"] == "person")
            views[row["record_id"]]["_direct_person"] = \
                index[person_ref]["payload"]["person"]
        for org in ("OrgA", "OrgB"):
            result = engine.evaluate_authority(
                world, views, org, "p-one", 30, "lane-a", 4)
            self.assertTrue(result["ok"], msg=org)
        # 收回 OrgB 的转委后，同一人立刻不能再代表 OrgB
        auth_b["payload"]["delegate_to"] = []
        views = engine._effective_authorities(world)
        for row in world:
            if row["kind"] != "authority":
                continue
            person_ref = next(ref for ref in row["relates_to"]
                              if index[ref]["kind"] == "person")
            views[row["record_id"]]["_direct_person"] = \
                index[person_ref]["payload"]["person"]
        self.assertFalse(engine.evaluate_authority(
            world, views, "OrgB", "p-one", 30, "lane-a", 4)["ok"])
        self.assertTrue(engine.evaluate_authority(
            world, views, "OrgA", "p-one", 30, "lane-a", 4)["ok"])


class CapacitySyntheticTests(unittest.TestCase):
    def _world_with_two_groups(self, cap=10):
        world = base_world()
        world.append({
            "observed": 10, "source": "operators", "kind": "group",
            "record_id": "g2", "relates_to": ["plan-1"],
            "payload": {"team": "OrgB", "area": "lane-a",
                        "headcount": 7, "from": 40, "until": 100}})
        # 保单同时允许两组
        policy = next(r for r in world if r["record_id"] == "pol-1")
        policy["payload"]["allowed_groups"] = ["g1", "g2"]
        policy["payload"]["shared_headcount"] = cap
        policy["relates_to"].append("g2")
        return world

    def test_over_capacity_windows_and_remaining_margin(self):
        world = self._world_with_two_groups(cap=10)
        commitment(world, "p-one", "OrgA", 6)
        commitment(world, "p-two", "OrgB", 7, group_id="g2",
                   authority_id="auth-b")
        view = engine.derive(world)
        q = view["capacity"]["pol-1"]
        # 重叠段 [40,80) 待办理合计 13 人，超出 10
        self.assertIn([40, 80], q["over_cap_windows"])
        seg = next(s for s in q["segments"] if s["window"] == [40, 80])
        self.assertEqual(seg["committed_total"], 13)
        self.assertEqual(seg["cap"] - seg["committed_total"], -3)
        # 非重叠段仍有独立余量
        solo = next(s for s in q["segments"] if s["window"] == [20, 40])
        self.assertEqual(solo["remaining"], 10)

    def test_admission_consumes_shared_margin_for_adjacent_slots(self):
        world = self._world_with_two_groups(cap=20)
        commitment(world, "p-one", "OrgA", 6)
        commitment(world, "p-two", "OrgB", 7, group_id="g2",
                   authority_id="auth-b")
        # 先接纳 g1
        world.append({
            "observed": 30, "source": "operators", "kind": "receipt",
            "record_id": "rc1", "relates_to": world[-2]["relates_to"],
            "payload": {"facility_ref": "F1", "state": "accepted",
                        "received_at": 30, "groups": ["g1"]}})
        view = engine.derive(world)
        seg = next(s for s in view["capacity"]["pol-1"]["segments"]
                   if s["window"] == [40, 80])
        accepted = [a for a in seg["allocations"] if a["state"] == "accepted"]
        self.assertEqual([a["group"] for a in accepted], ["g1"])
        self.assertEqual(seg["used"], 6)

    def test_partial_withdraw_moves_reservation_to_active_policy(self):
        world = self._world_with_two_groups(cap=20)
        # pol-1 只承接 g2；g1 仅有自己的专属保单
        main_policy = next(r for r in world if r["record_id"] == "pol-1")
        main_policy["payload"]["allowed_groups"] = ["g2"]
        commitment(world, "p-one", "OrgA", 6)
        world.append({
            "observed": 25, "source": "cover", "kind": "policy",
            "record_id": "pol-2", "relates_to": ["g1"],
            "payload": {"policy": "P2", "allowed_groups": ["g1"],
                        "shared_headcount": 6, "from": 20, "until": 90,
                        "coverage": ["lane-a", "warmup"]}})
        world.append({
            "observed": 30, "source": "operators", "kind": "receipt",
            "record_id": "rc1", "relates_to": ["pol-2"],
            "payload": {"facility_ref": "F1", "state": "accepted",
                        "received_at": 30, "groups": ["g1"]}})
        world.append({
            "observed": 35, "source": "cover", "kind": "withdraw",
            "record_id": "cut", "relates_to": ["pol-2"],
            "payload": {"at": 35, "groups": ["g1"], "areas": ["lane-a"]}})
        view = engine.derive(world)
        # 无有效保单承接：额度仍占住在撤回保单上，标记 reserved 待查明
        pol2 = view["capacity"]["pol-2"]
        reserved = [a for s in pol2["segments"] for a in s["allocations"]
                    if a["state"] == "reserved" and a["group"] == "g1"]
        self.assertTrue(reserved)
        self.assertTrue(all(s["pending"] == 0 for s in pol2["segments"]))
        group = next(g for g in view["groups"] if g["group"] == "g1")
        self.assertEqual(group["bucket"], "onsite")
        self.assertTrue(any(g["code"] == "cover-missing" for g in group["gaps"]))

    def test_withdraw_with_active_fallback_reserves_on_fallback(self):
        world = self._world_with_two_groups(cap=20)
        commitment(world, "p-one", "OrgA", 6)
        world.append({
            "observed": 25, "source": "cover", "kind": "policy",
            "record_id": "pol-2", "relates_to": ["g1"],
            "payload": {"policy": "P2", "allowed_groups": ["g1"],
                        "shared_headcount": 6, "from": 20, "until": 90,
                        "coverage": ["lane-a", "warmup"]}})
        world.append({
            "observed": 30, "source": "operators", "kind": "receipt",
            "record_id": "rc1", "relates_to": ["pol-2"],
            "payload": {"facility_ref": "F1", "state": "accepted",
                        "received_at": 30, "groups": ["g1"]}})
        world.append({
            "observed": 35, "source": "cover", "kind": "withdraw",
            "record_id": "cut", "relates_to": ["pol-2"],
            "payload": {"at": 35, "groups": ["g1"], "areas": ["lane-a"]}})
        view = engine.derive(world)
        # pol-1 仍有效：预留转移到 pol-1，pol-2 不再计数
        self.assertTrue(all(s["used"] == 0
                            for s in view["capacity"]["pol-2"]["segments"]))
        main = view["capacity"]["pol-1"]
        reserved = [a for s in main["segments"] for a in s["allocations"]
                    if a["state"] == "reserved" and a["group"] == "g1"]
        self.assertTrue(reserved)


class PortalTests(unittest.TestCase):
    def setUp(self):
        _, records = load()
        self.desk = Desk(records)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(self.desk))
        self.worker = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.root = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.worker.join(timeout=2)
        self.server.server_close()

    def _call(self, method, path, body=None):
        data = (json.dumps(body, ensure_ascii=False).encode()
                if body is not None else None)
        req = urllib.request.Request(
            self.root + path, data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.load(error)

    def test_role_isolation(self):
        _, club = self._call("GET", "/portal/club")
        _, cover = self._call("GET", "/portal/cover")
        _, operators = self._call("GET", "/portal/operators")
        self.assertEqual({g["team"] for g in club["my_groups"]},
                         {"WinterClub", "TownYouth"})
        self.assertNotIn("my_authorities", cover)
        self.assertNotIn("my_policies", club)
        self.assertIn("onsite_matters", operators)
        self.assertEqual(
            [m["group"] for m in operators["onsite_matters"]], ["group-b"])

    def test_admit_pending_group_then_bucket_moves(self):
        status, payload = self._call(
            "POST", "/actions/admit",
            {"group": "group-c", "facility_ref": "A-21"})
        self.assertEqual(status, 201)
        self.assertEqual(payload["group_state"]["bucket"], "accepted")
        _, review = self._call("GET", "/review")
        self.assertIn("group-c", review["buckets"]["accepted"])

    def test_admit_onsite_group_rejected_with_rebook_choices(self):
        status, payload = self._call(
            "POST", "/actions/admit",
            {"group": "group-b", "facility_ref": "A-99"})
        self.assertEqual(status, 409)
        self.assertTrue(payload["rebook"])

    def test_commitment_requires_authority(self):
        status, payload = self._call("POST", "/actions/commitment", {
            "group": "group-b", "person": "p-kai",
            "responsible_org": "TownYouth", "headcount": 5})
        self.assertEqual(status, 409)
        self.assertEqual(payload["evaluation"]["code"], "no-authority")

    def test_supplement_insurance_then_rebook_becomes_feasible(self):
        # 补保：为 group-b 的晚时段提供独立保单（含共用区域）
        status, payload = self._call("POST", "/actions/cover-reply", {
            "kind": "policy",
            "payload": {"policy": "Q-60", "allowed_groups": ["group-b"],
                        "shared_headcount": 7, "from": 150, "until": 180,
                        "coverage": ["lane-b", "warmup"]},
            "relates_to": ["group-b", "shared-plan"]})
        self.assertEqual(status, 201)
        # 仍因无授权不可办，补保只解决承保缺项
        status, payload = self._call("POST", "/actions/rebook", {
            "group": "group-b", "area": "lane-b",
            "from": 170, "until": 178, "headcount": 5})
        self.assertEqual(status, 409)
        self.assertTrue(any(g["code"] == "no-authority"
                            for g in payload["evaluation"]["gaps"]))
        # 承保缺项已消失
        self.assertTrue(payload["evaluation"]["cover"]["ok"])

    def test_rebook_rejected_for_valid_admission(self):
        status, payload = self._call("POST", "/actions/rebook", {
            "group": "group-a", "area": "lane-a",
            "from": 200, "until": 210, "headcount": 3})
        self.assertEqual(status, 409)

    def test_generic_observation_feed_and_as_of(self):
        status, payload = self._call("POST", "/observations", {
            "source": "teams", "kind": "person",
            "payload": {"issuer": "TownYouth", "sub": "m9",
                        "person": "p-new", "expires": 500},
            "relates_to": []})
        self.assertEqual(status, 201)
        status, old = self._call("GET", "/review?as_of=90")
        self.assertEqual(status, 200)
        self.assertNotIn("p-new",
                         [p["payload"]["person"] for p in old["persons"]])

    def test_unknown_role_404(self):
        status, _ = self._call("GET", "/portal/banker")
        self.assertEqual(status, 404)


class JournalTests(unittest.TestCase):
    def test_journal_persists_local_actions(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "actions.jsonl"
            _, records = load()
            desk = Desk(records, journal)
            desk.admit({"group": "group-c", "facility_ref": "A-21"})
            reloaded = Desk(records, journal)
            view = reloaded.view()
            self.assertIn("group-c", view["buckets"]["accepted"])
            lines = [json.loads(line) for line in
                     journal.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(lines[0]["kind"], "receipt")


if __name__ == "__main__":
    unittest.main()
