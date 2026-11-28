"""认证、转接门控、交付核验与结算的业务规则测试。"""
import copy
import unittest

from transcript import load
from control import Snapshot, LIVE, REPLAY


class EngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _, cls.records = load()

    def snap(self, now):
        return Snapshot.build(self.records, now=now)

    def decide(self, snap, *, at, merchant="cedar", trade_ref="B-900",
               kind=LIVE, segment, zone="N", device="box-r"):
        return snap.decide(merchant=merchant, trade_ref=trade_ref, kind=kind,
                           segment=segment, zone=zone, device=device, at=at)

    # ---------------------------------------------------------- 身份与认领
    def test_claim_requires_matching_identity_and_device(self):
        snap = self.snap(45)
        claim = next(c for c in snap.claims if c.record_id == "old-claim")
        self.assertTrue(claim.verified)
        self.assertEqual(claim.device, "box-l")
        transfer = snap.transfer_for("B-900")
        self.assertTrue(transfer.valid)
        self.assertEqual(transfer.new_device, "box-r")

    def test_same_sub_number_stays_scoped_to_merchant(self):
        # c-unrelated 的 sub 与白桦会员同为 "21"，但绑定的是独立席位 C-500，
        # 不能凭相同会员编号把两份购买记录合成一份权限。
        tampered = copy.deepcopy(self.records)
        switch = next(r for r in tampered if r["record_id"] == "switch-a")
        switch["relates_to"] = ["seat-5", "b-member", "c-unrelated", "proof-r"]
        snap = Snapshot.build(tampered)
        transfer = snap.transfer_for("B-900")
        self.assertFalse(transfer.valid)
        self.assertIn("transfer_member_bound_elsewhere", transfer.reasons)

    def test_unverified_claim_cannot_link_viewer(self):
        tampered = copy.deepcopy(self.records)
        claim = next(r for r in tampered if r["record_id"] == "old-claim")
        claim["relates_to"] = ["seat-5", "b-member", "proof-r"]
        # 让设备持有核验指向另一位观众。
        proof = next(r for r in tampered if r["record_id"] == "proof-r")
        proof["payload"]["viewer_claim"] = "viewer-94"
        # 重新构造一份指向 proof-r 的白桦认领。
        new_claim = copy.deepcopy(claim)
        new_claim["record_id"] = "bad-claim"
        new_claim["observed"] = 16
        new_claim["relates_to"] = ["seat-5", "b-member", "proof-r"]
        tampered.append(new_claim)
        snap = Snapshot.build(tampered)
        bad = next(c for c in snap.claims if c.record_id == "bad-claim")
        self.assertFalse(bad.verified)
        self.assertIn("claim_viewer_mismatch", bad.reasons)

    # ---------------------------------------------------------- 转接门控
    def test_new_end_waits_while_old_end_offline_window_open(self):
        snap = self.snap(25)
        decision = self.decide(snap, at=25, segment="jump-3")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons, ["await_old_end_stop"])
        self.assertEqual(decision.wait_until, 30)
        view = snap.control("B-900")
        self.assertEqual(view["transfer"]["state"], "awaiting_old_end")
        self.assertIn("等待旧端", view["transfer"]["pending_step"])
        self.assertEqual(view["controller"]["merchant"], "birch")

    def test_new_end_resumes_after_offline_window_expires(self):
        # t=30 为租约/离线窗口截止（不含），t=31 旧端被认定已停止。
        snap = self.snap(31)
        decision = self.decide(snap, at=31, segment="jump-3")
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.rights_version, 2)
        view = snap.control("B-900")
        self.assertEqual(view["transfer"]["state"], "completed")
        self.assertEqual(view["transfer"]["completed_at"], 31)
        self.assertEqual(view["controller"],
                         {"merchant": "cedar", "device": "box-r", "member_sub": "95"})

    def test_pending_transfer_does_not_destroy_purchased_rights(self):
        # 转接等待期间旧端仍可在已获准窗口内逐段接收，权利没有被销掉。
        snap = self.snap(25)
        inside = self.decide(
            snap, at=25, merchant="birch", device="box-l",
            segment="jump-1", zone="N")
        self.assertTrue(inside.allowed)
        not_granted = self.decide(
            snap, at=25, merchant="birch", device="box-l",
            segment="jump-3", zone="N")
        self.assertFalse(not_granted.allowed)
        self.assertEqual(not_granted.reasons, ["offline_segment_not_granted"])

    def test_offline_window_deadline_is_exclusive(self):
        # t=30 是窗口截止时刻（不含）：仍在等待，t=31 才算旧端停止。
        waiting = self.snap(30)
        self.assertEqual(waiting.control("B-900")["transfer"]["state"],
                         "awaiting_old_end")
        decision = self.decide(waiting, at=30, segment="jump-3")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.wait_until, 30)
        ready = self.snap(31)
        self.assertEqual(ready.control("B-900")["transfer"]["state"],
                         "completed")

    def test_explicit_stop_release_does_not_wait_for_window(self):
        tampered = copy.deepcopy(self.records)
        tampered.append({
            "observed": 25, "source": "birch", "kind": "stop",
            "record_id": "old-stop", "relates_to": ["old-window"],
            "payload": {"reachable": False, "confirmed": True},
        })
        snap = Snapshot.build(tampered, now=26)
        decision = self.decide(snap, at=26, segment="jump-3")
        self.assertTrue(decision.allowed)
        self.assertEqual(snap.control("B-900")["transfer"]["state"], "ready")

    def test_offline_cap_uses_min_of_lease_and_event_window(self):
        from control import offline_deadline
        snap = self.snap(25)
        lease = snap.lease_by_id("old-window")
        seat = snap.seats["B-900"]
        # 离线从 t=22 起，赛事方窗口 12 秒 => 34，但租约 30 先到期。
        self.assertEqual(offline_deadline(lease, 22, seat), 30)
        at_cap = self.decide(
            snap, at=30, merchant="birch", device="box-l",
            segment="jump-2", zone="N")
        self.assertFalse(at_cap.allowed)
        self.assertIn("old_end_scope_locked", at_cap.reasons)

    # ---------------------------------------------------------- 许可与内容
    def test_updated_permission_governs_new_end_but_old_receipts_stand(self):
        snap = self.snap(46)
        # v2 只保留 jump-3 的直播授权；已购回看单独保留。
        live_old = self.decide(snap, at=46, segment="jump-1")
        self.assertFalse(live_old.allowed)
        self.assertEqual(live_old.rights_version, 2)
        self.assertIn("segment_not_licensed", live_old.reasons)
        replay = self.decide(snap, at=45, kind=REPLAY, segment="jump-1")
        self.assertTrue(replay.allowed)
        self.assertEqual(replay.rights_version, 1)

    def test_public_segment_does_not_unlock_protected_content(self):
        snap = self.snap(25)
        warmup = self.decide(
            snap, at=25, merchant="birch", device="box-l", segment="warmup")
        self.assertTrue(warmup.allowed)
        self.assertEqual(warmup.basis, "public_segment")
        protected = self.decide(
            snap, at=25, merchant="birch", device="box-l", segment="jump-3")
        self.assertFalse(protected.allowed)

    def test_independent_seat_cannot_borrow_another_seats_identity(self):
        snap = self.snap(25)
        decision = self.decide(
            snap, at=25, merchant="cedar", trade_ref="C-500",
            kind=REPLAY, segment="jump-1", device="box-l")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons, ["identity_not_linked"])

    # ---------------------------------------------------------- 恢复
    def test_recovery_freezes_old_device_but_keeps_recovery_open(self):
        snap = self.snap(46)
        frozen = self.decide(
            snap, at=46, merchant="birch", device="box-l", segment="jump-1")
        self.assertFalse(frozen.allowed)
        self.assertIn("recovery_freeze", frozen.reasons)
        view = snap.control("B-900")
        self.assertEqual(view["recovery"]["missing_device"], "box-l")
        self.assertIn("恢复中", view["recovery"]["reason"])
        # 新设备的正常观看不受恢复影响。
        resumed = self.decide(snap, at=46, segment="jump-3")
        self.assertTrue(resumed.allowed)

    # ---------------------------------------------------------- 交付与结算
    def test_late_confirmation_judged_at_delivery_time(self):
        pending = Snapshot.build(self.records, now=28)
        unknown = pending.deliveries["B-seg-2"]
        self.assertEqual(unknown.state, "unknown")
        status, reasons, version = pending.validate_delivery(unknown)
        self.assertEqual(status, "pending_confirmation")
        snap = self.snap(45)
        late = snap.deliveries["B-seg-2"]
        self.assertEqual(late.state, "served")
        self.assertEqual(late.served_at, 27)
        status, reasons, version = snap.validate_delivery(late)
        self.assertEqual(status, "valid")
        self.assertEqual(version, 1)  # 按 t=27 当时的授权版本

    def test_repeated_delivery_report_is_idempotent(self):
        snap = self.snap(45)
        merged = snap.deliveries["B-seg-1"]
        self.assertEqual(merged.duplicate_record_ids, ["old-part-retry"])
        settlement = snap.settlement()
        refs = [item["delivery_ref"] for item in settlement["billable"]]
        self.assertEqual(sorted(refs), ["B-seg-1", "B-seg-2"])
        self.assertEqual(settlement["duplicate_delivery_records"],
                         ["old-part-late", "old-part-retry"])
        # B-seg-2 已有效送达但尚无结算条目，不向未送达片段收费。
        self.assertEqual([r["delivery_ref"] for r in settlement["open_billable"]],
                         ["B-seg-2"])
        self.assertEqual(settlement["charges_matched"],
                         [{"delivery_ref": "B-seg-1", "charge_record": "ledger-a",
                           "merchant": "birch", "units": 1}])

    def test_merchant_only_sees_own_receipts(self):
        snap = self.snap(45)
        self.assertEqual({r["delivery_ref"] for r in snap.merchant_receipts("birch")},
                         {"B-seg-1", "B-seg-2"})
        self.assertEqual(snap.merchant_receipts("cedar"), [])

    def test_rights_owner_reconciles_omissions_without_false_overlap(self):
        snap = self.snap(45)
        self.assertEqual(snap.overlaps(), [])
        omissions = snap.omissions()
        self.assertEqual([(o["record_id"], o["segment"]) for o in omissions],
                         [("play-c", "jump-3"), ("replay-ask", "jump-1")])

    def test_snapshot_time_travel(self):
        # 截至 t=22 转接请求（t=23）尚未进入资料，视图里不应出现转接。
        early = self.snap(22)
        self.assertIsNone(early.transfer_for("B-900"))
        later = self.snap(23)
        self.assertIsNotNone(later.transfer_for("B-900"))
        self.assertEqual(early.control("B-900")["transfer"], None)


if __name__ == "__main__":
    unittest.main()
