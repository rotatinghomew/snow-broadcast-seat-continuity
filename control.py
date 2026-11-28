"""本地观看认证与分段交付控制引擎。

引擎只消费 ``transcript`` 载入的合成来件（dict 列表），不做任何网络 IO。
所有时间均为相对节目准备时刻的整数秒，时段统一为含起点、不含终点。

业务要点对应：
- 会员身份 ``(merchant, sub)`` 只在本商户有效，席位 ``trade_ref`` 独立判断；
- 认领与转接必须经席位本人确认，相同会员编号/同机旧登录不合并购买记录；
- 转接期间新端须等旧端丧失取片能力（显式停止或离线窗口到期）才能接续；
- 离线播放不得超出已获准短窗口，上限取 ``min(租约截止, 离线时刻+offline_max)``；
- 许可按版本在播放时点取值，待转接期间更新的规则只约束新端；
- 交付按 ``delivery_ref`` 幂等，迟到确认按交付时点的授权范围核验；
- 恢复期间旧设备冻结受保护交付，已正确交付的片段保留结算依据。
"""
from dataclasses import dataclass, field


# 公共片段不需要赛事许可，但公共播放不构成打开受限片段的引用。
LIVE = "live"
REPLAY = "replay"


@dataclass
class Programme:
    record_id: str
    public_segments: list
    protected_segments: list
    replay_segments: list
    phase: str


@dataclass
class Seat:
    record_id: str
    trade_ref: str
    owner: str
    kind: str
    offline_max: int


@dataclass
class Member:
    record_id: str
    merchant: str
    sub: str
    trade_ref: object
    expires: int


@dataclass
class Possession:
    record_id: str
    device: str
    viewer_claim: str
    expires: int


@dataclass
class Permission:
    record_id: str
    merchant: str
    zone: str
    kind: str
    version: int
    start: int
    until: int
    segments: object  # None 表示该内容类型的通常目录


@dataclass
class Claim:
    record_id: str
    at: int
    merchant: str
    trade_ref: str
    member_id: str
    possession_id: str
    device: str
    offer_kind: str
    zone: str
    verified: bool
    reasons: list


@dataclass
class Transfer:
    record_id: str
    at: int
    trade_ref: str
    old_member_id: str
    new_member_id: str
    possession_id: str
    new_device: str
    zone: str
    purpose: str
    owner_confirmed: bool
    valid: bool
    reasons: list


@dataclass
class Lease:
    record_id: str
    at: int
    merchant: str
    claim_id: str
    permission_id: str
    device: str
    start: int
    until: int
    offline_segments: list


@dataclass
class Connectivity:
    record_id: str
    at: int
    lease_id: str
    reachable: bool


@dataclass
class Delivery:
    ref: str
    segment: str
    merchant: str
    lease_id: str
    state: str
    served_at: object
    first_seen: int
    updates: list = field(default_factory=list)  # (record_id, observed, state)
    duplicate_record_ids: list = field(default_factory=list)


@dataclass
class Charge:
    record_id: str
    at: int
    ref: str
    merchant: str
    units: int


@dataclass
class Recovery:
    record_id: str
    at: int
    trade_ref: str
    device: str
    channel: str


@dataclass
class PlayRequest:
    record_id: str
    at: int
    merchant: str
    trade_ref: str
    kind: str
    segment: str
    zone: str
    device: str


@dataclass
class Decision:
    allowed: bool
    reasons: list
    segment: str
    kind: str
    rights_version: object = None
    wait_until: object = None
    lease: object = None
    basis: str = ""


def offline_deadline(lease, offline_at, seat):
    """离线播放的实际截止时刻：赛事方窗口上限与租约截止取小者。"""
    return min(lease.until, offline_at + seat.offline_max)


class Snapshot:
    """截至某一观测时刻的业务状态快照，派生所有认证与结算判断。"""

    def __init__(self):
        self.now = 0
        self.index = {}
        self.programme = None
        self.seats = {}
        self.members = []
        self.possessions = []
        self.permissions = []
        self.claims = []
        self.transfers = []
        self.leases = []
        self.connectivity = []
        self.deliveries = {}
        self.charges = []
        self.recoveries = []
        self.play_requests = []
        self.stop_events = []  # 预留：旧端显式停止确认 (lease_id, at)

    # ------------------------------------------------------------------ 构建
    @classmethod
    def build(cls, records, now=None):
        snap = cls()
        visible = [r for r in records if now is None or r["observed"] <= now]
        snap.now = max((r["observed"] for r in visible), default=0) if now is None else now
        snap.index = {r["record_id"]: r for r in visible}
        for row in visible:
            snap._ingest(row)
        return snap

    def _ingest(self, row):
        kind = row["kind"]
        source = row["source"]
        at = row["observed"]
        payload = row["payload"]
        if kind == "programme":
            self.programme = Programme(
                row["record_id"], payload["public_segments"],
                payload["protected_segments"], payload["replay_segments"],
                payload["phase"])
        elif kind == "seat":
            seat = Seat(row["record_id"], payload["trade_ref"], payload["owner"],
                        payload["kind"], payload["offline_max"])
            self.seats[seat.trade_ref] = seat
        elif kind == "member":
            self.members.append(Member(
                row["record_id"], source, payload["sub"],
                payload.get("trade_ref"), payload["expires"]))
        elif kind == "possession":
            self.possessions.append(Possession(
                row["record_id"], payload["device"],
                payload["viewer_claim"], payload["expires"]))
        elif kind == "permission":
            self.permissions.append(Permission(
                row["record_id"], payload["merchant"], payload["zone"],
                payload["kind"], payload["version"], payload["from"],
                payload["until"], payload.get("allowed_segments")))
        elif kind == "claim":
            self.claims.append(self._evaluate_claim(row))
        elif kind == "transfer-request":
            self.transfers.append(self._evaluate_transfer(row))
        elif kind == "window":
            claim_id = next(r for r in row["relates_to"] if self._kind_of(r) == "claim")
            permission_id = next(r for r in row["relates_to"]
                                 if self._kind_of(r) == "permission")
            self.leases.append(Lease(
                row["record_id"], at, source, claim_id, permission_id,
                payload["device"], payload["from"], payload["until"],
                payload["offline_segments"]))
        elif kind == "connectivity":
            lease_id = row["relates_to"][0]
            self.connectivity.append(
                Connectivity(row["record_id"], at, lease_id, payload["reachable"]))
        elif kind == "stop":  # 资料中尚未出现，引擎预留显式停止确认
            self.stop_events.append((row["relates_to"][0], at))
        elif kind == "delivery":
            self._ingest_delivery(row)
        elif kind == "charge":
            self.charges.append(Charge(
                row["record_id"], at, payload["delivery_ref"],
                payload["merchant"], payload["units"]))
        elif kind == "recovery":
            self.recoveries.append(Recovery(
                row["record_id"], at, payload["trade_ref"] if "trade_ref" in payload
                else self._seat_of(row["record_id"]),
                payload["missing_device"], payload["verified_channel"]))
        elif kind == "play-request":
            self.play_requests.append(PlayRequest(
                row["record_id"], at, source,
                self._seat_of(row["record_id"]), payload["kind"],
                payload["segment"], payload["zone"],
                self._device_of_request(row)))

    def _ingest_delivery(self, row):
        payload = row["payload"]
        ref = payload["delivery_ref"]
        lease_id = next((rid for rid in self._related(row["record_id"])
                         if self._kind_of(rid) == "window"), None)
        if ref not in self.deliveries:
            self.deliveries[ref] = Delivery(
                ref, payload["segment"], row["source"], lease_id,
                payload["state"], payload.get("served_at"), row["observed"],
                updates=[(row["record_id"], row["observed"], payload["state"])])
            return
        merged = self.deliveries[ref]
        merged.duplicate_record_ids.append(row["record_id"])
        merged.updates.append((row["record_id"], row["observed"], payload["state"]))
        # 补报只补充事实，不改变首次交付凭据；unknown 不覆盖已确认状态。
        if payload["state"] == "served" and merged.state != "served":
            merged.state = "served"
            merged.served_at = payload.get("served_at")

    # ------------------------------------------------------------- 来件核验
    def _evaluate_claim(self, row):
        payload = row["payload"]
        at = row["observed"]
        seat_id = next(r for r in row["relates_to"] if self._kind_of(r) == "seat")
        member_id = next(r for r in row["relates_to"] if self._kind_of(r) == "member")
        possession_id = next(r for r in row["relates_to"]
                             if self._kind_of(r) == "possession")
        seat = self._seat_by_record(seat_id)
        member = self._member(member_id)
        possession = self._possession(possession_id)
        reasons = []
        # 会员编号只在本商户有效：绑定的交易席位必须就是被认领席位。
        if member.trade_ref != seat.trade_ref:
            reasons.append("claim_member_seat_mismatch")
        if possession.viewer_claim != seat.owner:
            reasons.append("claim_viewer_mismatch")
        if member.expires <= at:
            reasons.append("claim_member_expired")
        if possession.expires <= at:
            reasons.append("claim_possession_expired")
        return Claim(row["record_id"], at, row["source"], seat.trade_ref,
                     member_id, possession_id, possession.device,
                     payload["offer_kind"], payload["zone"], not reasons, reasons)

    def _evaluate_transfer(self, row):
        payload = row["payload"]
        at = row["observed"]
        seat_id = next(r for r in row["relates_to"] if self._kind_of(r) == "seat")
        member_ids = [r for r in row["relates_to"] if self._kind_of(r) == "member"]
        possession_id = next(r for r in row["relates_to"]
                             if self._kind_of(r) == "possession")
        seat = self._seat_by_record(seat_id)
        old_member = self._member(member_ids[0])
        new_member = self._member(member_ids[1])
        possession = self._possession(possession_id)
        reasons = []
        if not payload.get("owner_confirmed"):
            reasons.append("transfer_not_confirmed")
        old_claim = next((c for c in self.claims
                          if c.trade_ref == seat.trade_ref
                          and c.member_id == old_member.record_id and c.verified), None)
        if old_claim is None:
            reasons.append("transfer_old_claim_missing")
        # 新商户身份若已绑定另一份独立购买记录，不得借同号会员并入本席位。
        if new_member.trade_ref is not None and new_member.trade_ref != seat.trade_ref:
            reasons.append("transfer_member_bound_elsewhere")
        if possession.viewer_claim != seat.owner:
            reasons.append("transfer_viewer_mismatch")
        if possession.expires <= at:
            reasons.append("transfer_possession_expired")
        if new_member.expires <= at:
            reasons.append("transfer_member_expired")
        return Transfer(row["record_id"], at, seat.trade_ref,
                        old_member.record_id, new_member.record_id,
                        possession_id, possession.device, payload["zone"],
                        payload["purpose"], bool(payload.get("owner_confirmed")),
                        not reasons, reasons)

    # ------------------------------------------------------------- 索引辅助
    def _kind_of(self, record_id):
        return self.index[record_id]["kind"]

    def _related(self, record_id):
        seen, stack = set(), [record_id]
        while stack:
            current = stack.pop()
            if current in seen or current not in self.index:
                continue
            seen.add(current)
            stack.extend(self.index[current]["relates_to"])
        return seen

    def _seat_of(self, record_id):
        for rid in self._related(record_id):
            if self._kind_of(rid) == "seat":
                return self.index[rid]["payload"]["trade_ref"]
        return None

    def _seat_by_record(self, record_id):
        return self.seats[self.index[record_id]["payload"]["trade_ref"]]

    def _member(self, record_id):
        row = self.index[record_id]
        payload = row["payload"]
        return Member(record_id, row["source"], payload["sub"],
                      payload.get("trade_ref"), payload["expires"])

    def _possession(self, record_id):
        payload = self.index[record_id]["payload"]
        return Possession(record_id, payload["device"],
                          payload["viewer_claim"], payload["expires"])

    def _device_of_request(self, row):
        for rid in row["relates_to"]:
            if self._kind_of(rid) == "possession":
                return self.index[rid]["payload"]["device"]
        return None

    def possession_for(self, device):
        return next((p for p in self.possessions if p.device == device), None)

    def member_by_id(self, member_id):
        return next((m for m in self.members if m.record_id == member_id), None)

    def claim_by_id(self, claim_id):
        return next((c for c in self.claims if c.record_id == claim_id), None)

    def lease_by_id(self, lease_id):
        return next((l for l in self.leases if l.record_id == lease_id), None)

    def transfer_for(self, trade_ref):
        return next((t for t in self.transfers if t.trade_ref == trade_ref), None)

    def recovery_for(self, trade_ref):
        return next((r for r in self.recoveries if r.trade_ref == trade_ref), None)

    def active_lease(self, device, at):
        return next((l for l in self.leases
                     if l.device == device and l.start <= at < l.until), None)

    def connectivity_state(self, lease_id, at):
        """返回租约在 at 时点最新的连通性；没有来件视为在线。"""
        events = [c for c in self.connectivity
                  if c.lease_id == lease_id and c.at <= at]
        if not events:
            return None
        return events[-1].reachable

    def permission_at(self, merchant, zone, kind, at):
        candidates = [p for p in self.permissions
                      if p.merchant == merchant and p.zone == zone
                      and p.kind == kind and p.start <= at < p.until]
        return max(candidates, key=lambda p: p.version) if candidates else None

    def _catalogue(self, kind):
        if kind == REPLAY:
            return self.programme.replay_segments
        return self.programme.protected_segments

    # ------------------------------------------------------------- 身份链
    def _linkage(self, trade_ref, merchant):
        """返回 (member_id, possession/device, role, claim/transfer)。"""
        claim = next((c for c in self.claims
                      if c.trade_ref == trade_ref and c.merchant == merchant
                      and c.verified), None)
        transfer = self.transfer_for(trade_ref)
        if claim is not None:
            role = "old"
            if transfer and transfer.valid and claim.member_id == transfer.new_member_id:
                role = "new"
            return claim.member_id, claim.device, role, claim, transfer
        if transfer and transfer.valid:
            new_member = self.member_by_id(transfer.new_member_id)
            if new_member and new_member.merchant == merchant:
                return transfer.new_member_id, transfer.new_device, "new", None, transfer
        return None

    def _frozen_device(self, device, at):
        return any(r.device == device and r.at <= at for r in self.recoveries)

    # ------------------------------------------------------------- 转接门控
    def _old_end_lease(self, transfer):
        old_member = self.member_by_id(transfer.old_member_id)
        claim = next((c for c in self.claims
                      if c.trade_ref == transfer.trade_ref
                      and c.member_id == old_member.record_id), None)
        if claim is None:
            return None
        return next((l for l in self.leases
                     if l.claim_id == claim.record_id
                     and l.start <= transfer.at < l.until), None)

    def stop_deadline(self, transfer):
        """旧端被认定丧失取片能力的时刻（截止时刻不含，须等到该时刻之后）。"""
        lease = self._old_end_lease(transfer)
        if lease is None:
            return transfer.at + 1
        for lease_id, at in self.stop_events:
            if lease_id == lease.record_id:
                return at
        seat = self.seats[transfer.trade_ref]
        offline_at = next((c.at for c in self.connectivity
                           if c.lease_id == lease.record_id
                           and not c.reachable and c.at <= transfer.at), None)
        if offline_at is None:
            return lease.until
        return offline_deadline(lease, offline_at, seat)

    def old_end_stopped(self, transfer, at):
        lease = self._old_end_lease(transfer)
        if lease is not None:
            for lease_id, stopped_at in self.stop_events:
                if lease_id == lease.record_id and stopped_at <= at:
                    return True
        # 没有显式停止确认时，等待离线窗口（含租约截止，区间不含终点）到期。
        return at > self.stop_deadline(transfer)

    # ------------------------------------------------------------- 播放裁决
    def decide(self, *, merchant, trade_ref, kind, segment, zone, device, at):
        """对一次播放请求做认证与交付控制裁决。"""
        reasons = []
        seat = self.seats.get(trade_ref)
        if seat is None:
            return Decision(False, ["seat_not_found"], segment, kind)
        linkage = self._linkage(trade_ref, merchant)
        permission = None
        lease = None
        wait_until = None
        if linkage is None:
            reasons.append("identity_not_linked")
            member = possession = None
            role = None
            transfer = self.transfer_for(trade_ref)
        else:
            member_id, linked_device, role, _, transfer = linkage
            member = self.member_by_id(member_id)
            possession = self.possession_for(device)
            if member is None or member.expires <= at:
                reasons.append("member_expired")
            if possession is None or possession.viewer_claim != seat.owner:
                reasons.append("device_not_proven")
            elif possession.expires <= at:
                reasons.append("device_possession_expired")
            elif device != linked_device:
                reasons.append("device_not_linked")

        # 公共画面始终可播，但它不会替受限片段解锁。
        if segment in self.programme.public_segments:
            return Decision(not reasons, reasons, segment, kind, basis="public_segment")

        if linkage is not None and self._frozen_device(device, at):
            reasons.append("recovery_freeze")

        catalogue = self._catalogue(kind)
        if kind == REPLAY and seat.kind not in ("full", REPLAY):
            reasons.append("seat_kind_not_covered")
        if kind == LIVE and seat.kind != "full":
            reasons.append("seat_kind_not_covered")
        if segment not in catalogue:
            reasons.append("segment_not_in_catalog")
        permission = self.permission_at(merchant, zone, kind, at)
        if permission is None:
            reasons.append("permission_not_active")
        elif segment not in (permission.segments if permission.segments is not None
                             else catalogue):
            reasons.append("segment_not_licensed")

        if transfer and transfer.valid and linkage is not None:
            if role == "new" and not self.old_end_stopped(transfer, at):
                wait_until = self.stop_deadline(transfer)
                reasons.append("await_old_end_stop")
            elif role == "old" and at >= transfer.at:
                # 转接提出后旧端只能收尾已获准租约内的片段，不得扩大范围。
                lease = self.active_lease(device, at)
                if lease is None:
                    reasons.append("old_end_scope_locked")
                elif self.connectivity_state(lease.record_id, at) is False:
                    if segment not in lease.offline_segments:
                        reasons.append("offline_segment_not_granted")
                    deadline = offline_deadline(
                        lease,
                        next(c.at for c in self.connectivity
                             if c.lease_id == lease.record_id and not c.reachable),
                        seat)
                    if at >= deadline:
                        reasons.append("offline_window_exceeded")

        return Decision(not reasons, reasons, segment, kind,
                        rights_version=permission.version if permission else None,
                        wait_until=wait_until,
                        lease=lease.record_id if lease else None,
                        basis="licensed_segment" if not reasons else "")

    # ------------------------------------------------------------- 控制权视图
    def _new_end_play(self, transfer):
        new_member = self.member_by_id(transfer.new_member_id)
        for request in self.play_requests:
            if request.merchant != new_member.merchant:
                continue
            decision = self.decide(
                merchant=request.merchant, trade_ref=request.trade_ref,
                kind=request.kind, segment=request.segment, zone=request.zone,
                device=request.device, at=request.at)
            if decision.allowed:
                return request, decision
        return None

    def control(self, trade_ref):
        seat = self.seats.get(trade_ref)
        if seat is None:
            return None
        transfer = self.transfer_for(trade_ref)
        recovery = self.recovery_for(trade_ref)
        old_claim = next((c for c in self.claims
                          if c.trade_ref == trade_ref and c.verified), None)
        controller = {"merchant": old_claim.merchant, "device": old_claim.device,
                      "member_sub": self.member_by_id(old_claim.member_id).sub}
        transfer_view = None
        if transfer and transfer.valid:
            stopped = self.old_end_stopped(transfer, self.now)
            new_play = self._new_end_play(transfer) if stopped else None
            if not stopped:
                state = "awaiting_old_end"
            elif new_play is None:
                state = "ready"
            else:
                state = "completed"
            deadline = self.stop_deadline(transfer)
            lease = self._old_end_lease(transfer)
            pending_step = None
            if state == "awaiting_old_end":
                pending_step = (f"等待旧端 {lease.device} 停止取片："
                                f"离线窗口将于 {deadline} 到期")
            new_member = self.member_by_id(transfer.new_member_id)
            transfer_view = {
                "record_id": transfer.record_id, "state": state,
                "wait_until": deadline if state == "awaiting_old_end" else None,
                "pending_step": pending_step,
                "new_merchant": new_member.merchant,
                "new_device": transfer.new_device,
                "completed_at": new_play[0].at if new_play else None,
            }
            if state in ("ready", "completed"):
                controller = {"merchant": new_member.merchant,
                              "device": transfer.new_device,
                              "member_sub": new_member.sub}
        viewable = self.viewable(trade_ref)
        return {
            "as_of": self.now,
            "trade_ref": trade_ref,
            "owner": seat.owner,
            "seat_kind": seat.kind,
            "phase": self.programme.phase if self.programme else None,
            "controller": controller,
            "transfer": transfer_view,
            "recovery": None if recovery is None else {
                "record_id": recovery.record_id,
                "missing_device": recovery.device,
                "since": recovery.at,
                "reason": (f"设备 {recovery.device} 遗失，凭 {recovery.channel} "
                           "已核明渠道恢复中，旧设备受保护交付已冻结"),
            },
            "viewable": viewable,
        }

    def viewable(self, trade_ref):
        seat = self.seats[trade_ref]
        linkage = self._linkage(trade_ref, self._current_merchant(trade_ref))
        if linkage is None:
            return []
        member_id, device, role, claim, transfer = linkage
        merchant = self.member_by_id(member_id).merchant
        zone = claim.zone if claim is not None else transfer.zone
        entries = []
        for segment in self.programme.public_segments:
            entries.append({"segment": segment, "kind": "public",
                            "allowed": True, "basis": "public_segment"})
        for segment in self.programme.protected_segments:
            for kind in (LIVE, REPLAY):
                if kind == REPLAY and segment not in self.programme.replay_segments:
                    continue
                decision = self.decide(
                    merchant=merchant, trade_ref=trade_ref, kind=kind,
                    segment=segment, zone=zone, device=device, at=self.now)
                entry = {"segment": segment, "kind": kind,
                         "allowed": decision.allowed,
                         "reasons": decision.reasons,
                         "rights_version": decision.rights_version,
                         "wait_until": decision.wait_until}
                permission = self.permission_at(merchant, "N", kind, self.now)
                if permission is not None:
                    entry["licensed_until"] = permission.until
                entries.append(entry)
        transfer = self.transfer_for(trade_ref)
        if transfer and transfer.valid and role == "new" and \
                not self.old_end_stopped(transfer, self.now):
            lease = self._old_end_lease(transfer)
            entries.append({
                "segment": None, "kind": "old_end_window",
                "allowed": True,
                "device": lease.device,
                "licensed_until": self.stop_deadline(transfer),
                "offline_segments": list(lease.offline_segments),
                "basis": "旧端已获准的收尾窗口，转接期间不并入新端权限",
            })
        return entries

    def _current_merchant(self, trade_ref):
        transfer = self.transfer_for(trade_ref)
        if transfer and transfer.valid and self.old_end_stopped(transfer, self.now):
            return self.member_by_id(transfer.new_member_id).merchant
        claim = next((c for c in self.claims
                      if c.trade_ref == trade_ref and c.verified), None)
        return claim.merchant

    # ------------------------------------------------------------- 交付与结算
    def validate_delivery(self, merged):
        """按交付时点（而非补报时点）核验授权范围与交付凭据。"""
        if merged.state != "served":
            return "pending_confirmation", [], None
        lease = self.lease_by_id(merged.lease_id)
        claim = self.claim_by_id(lease.claim_id)
        seat = self.seats[claim.trade_ref]
        at = merged.served_at
        reasons = []
        if not (lease.start <= at < lease.until):
            reasons.append("outside_lease_window")
        permission_row = self.index[lease.permission_id]
        payload = permission_row["payload"]
        permission = self.permission_at(
            payload["merchant"], payload["zone"], payload["kind"], at)
        version = permission.version if permission else None
        if permission is None:
            reasons.append("permission_not_active")
        elif merged.segment not in (
                permission.segments if permission.segments is not None
                else self.programme.protected_segments):
            reasons.append("segment_not_licensed")
        offline_at = next((c.at for c in self.connectivity
                           if c.lease_id == lease.record_id
                           and not c.reachable and c.at <= at), None)
        if offline_at is not None:
            if merged.segment not in lease.offline_segments:
                reasons.append("offline_segment_not_granted")
            if at >= offline_deadline(lease, offline_at, seat):
                reasons.append("offline_window_exceeded")
        return ("valid" if not reasons else "invalid"), reasons, version

    def _receipt(self, merged):
        status, reasons, version = self.validate_delivery(merged)
        lease = self.lease_by_id(merged.lease_id)
        claim = self.claim_by_id(lease.claim_id)
        return {
            "delivery_ref": merged.ref,
            "merchant": merged.merchant,
            "trade_ref": claim.trade_ref,
            "segment": merged.segment,
            "lease": merged.lease_id,
            "state": merged.state,
            "status": status,
            "reasons": reasons,
            "served_at": merged.served_at,
            "rights_version": version,
            "duplicate_record_ids": list(merged.duplicate_record_ids),
        }

    def merchant_receipts(self, merchant):
        return [self._receipt(d) for d in self.deliveries.values()
                if d.merchant == merchant]

    def settlement(self):
        receipts = [self._receipt(d) for d in self.deliveries.values()]
        billable = [r for r in receipts if r["status"] == "valid"]
        pending = [r for r in receipts if r["status"] == "pending_confirmation"]
        invalid = [r for r in receipts if r["status"] == "invalid"]
        charges_by_ref = {}
        for charge in self.charges:
            charges_by_ref.setdefault(charge.ref, []).append(charge)
        matched, open_billable, duplicate_charge_records = [], [], []
        for ref, entries in charges_by_ref.items():
            if len(entries) > 1:
                duplicate_charge_records.extend(c.record_id for c in entries[1:])
            receipt = next((r for r in receipts if r["delivery_ref"] == ref), None)
            if receipt and receipt["status"] == "valid":
                matched.append({"delivery_ref": ref,
                                "charge_record": entries[0].record_id,
                                "merchant": entries[0].merchant,
                                "units": entries[0].units})
        charged = {item["delivery_ref"] for item in matched}
        for receipt in billable:
            if receipt["delivery_ref"] not in charged:
                open_billable.append(receipt)
        totals = {}
        for receipt in billable:
            bucket = totals.setdefault(
                receipt["merchant"],
                {"billable_receipts": 0, "charged_units": 0, "open_receipts": 0})
            bucket["billable_receipts"] += 1
        for item in matched:
            totals[item["merchant"]]["charged_units"] += item["units"]
        for receipt in open_billable:
            totals[receipt["merchant"]]["open_receipts"] += 1
        return {
            "as_of": self.now,
            "billable": billable,
            "pending_confirmation": pending,
            "invalid": invalid,
            "duplicate_delivery_records": sorted(
                rid for r in receipts for rid in r["duplicate_record_ids"]),
            "duplicate_charge_records": sorted(duplicate_charge_records),
            "charges_matched": matched,
            "open_billable": open_billable,
            "merchant_totals": totals,
        }

    def overlaps(self):
        """版权方核对：同一席位同一片段是否被两个商户重叠交付。"""
        grouped = {}
        for merged in self.deliveries.values():
            receipt = self._receipt(merged)
            if receipt["status"] != "valid":
                continue
            grouped.setdefault((receipt["trade_ref"], receipt["segment"]), []).append(
                receipt)
        findings = []
        for (trade_ref, segment), items in grouped.items():
            merchants = {item["merchant"] for item in items}
            if len(merchants) > 1:
                findings.append({"trade_ref": trade_ref, "segment": segment,
                                 "merchants": sorted(merchants),
                                 "receipts": items})
        return findings

    def omissions(self):
        """版权方核对：已获准播放但没有任何送达回执的片段。"""
        findings = []
        for request in self.play_requests:
            decision = self.decide(
                merchant=request.merchant, trade_ref=request.trade_ref,
                kind=request.kind, segment=request.segment, zone=request.zone,
                device=request.device, at=request.at)
            if not decision.allowed:
                continue
            has_receipt = any(
                d.merchant == request.merchant and d.segment == request.segment
                and d.state == "served"
                for d in self.deliveries.values())
            if not has_receipt:
                findings.append({
                    "record_id": request.record_id,
                    "trade_ref": request.trade_ref,
                    "merchant": request.merchant,
                    "segment": request.segment,
                    "kind": request.kind,
                    "requested_at": request.at,
                    "reason": "已获准但缺少送达回执",
                })
        return findings
