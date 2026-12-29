"""Single-Gateway Onboarding-Assistant service (Stage 1.5 part 2).

Orchestrates the three operator-guided repair flows that surface when a
host has only one gateway attached and existing devices need to be
brought back into sync with it.

Cases (operator picks one in the wizard):
    A) "Devices RF-compatible, only re-pair needed" -- Discover +
       SET_GROUP sweep over all (or selected) known devices. Exact fix
       for the 2026-05-20 bench observation where IDENTIFY_REPLY landed
       at the host but auto-restore was skipped because the device
       wasn't in the RAM repo (is_known_device=False gate). The
       explicit SET_GROUP send is what gets the WLED's
       learnMasterFromSender() called and unlocks future auto-restore.
    B) "Devices on old settings, migrate to new" -- The full
       "Devices ZUERST, Gateway DANACH" sequence:
         1. Gateway volatile-switch to OLD device settings.
         2. Discover devices on the old channel.
         3. Per-node OPC_RF_CONFIG push to NEW settings.
         4. Gateway persist-switch to NEW settings (reboots).
         5. Wait for reboot + auto-discovery, compare against the
            initial responder set to flag stranded devices.
    C) "Gateway -> device settings" (reverse direction) -- gateway
       switches to settings the devices already carry. No per-node
       push. Reboot triggers natural re-discovery.

The service is synchronous and returns a structured result dict; the
API layer wraps it in a TaskManager job so a long Case B (with reboot)
doesn't block the request thread.

Case D (settings unknown) is purely a UI hint -- no service entry
point. The wizard shows recovery options and points at the Channel
Scan that lands in Stage 3.
"""

from __future__ import annotations

import logging
from typing import Iterable, Optional

from ..domain.rf_policy import format_occupants, occupants_of
from .rf_migration_service import _rf_equal, count_as_moved, devices_on_channel, greet, ready_to_move
from .wait_report import wait_for_restart

logger = logging.getLogger(__name__)


# How long to wait for the gateway to come back after a persist-switch
# reboot in Case B / Case C. SX1262 init + USB-CDC enumeration on the
# ESP32-S3 takes ~2-3 s; we give a generous margin so the auto-discover
# pass after the wait actually finds the link.
_REBOOT_WAIT_S = 4.0


class OnboardingService:
    """Operator-driven repair flows for a single-gateway setup.

    Constructed with the live ``controller`` (which exposes the
    ``gateway_service`` and ``discovery_service`` attributes). All
    public methods return a result dict and never raise — the wrapping
    Task runner catches anything that slips through anyway.
    """

    def __init__(self, controller):
        self.controller = controller

    # ---- accessors --------------------------------------------------------

    @property
    def gateway_service(self):
        return self.controller.gateway_service

    @property
    def discovery_service(self):
        return self.controller.discovery_service

    # ---- shared helpers ---------------------------------------------------

    def gateway_of(self, network_id: Optional[str]) -> dict:
        """The gateway that cases B and C work with, and the network it serves.

        Returns ``{"transport", "network"}``, or ``{"error"}`` if it is not
        clear which gateway is meant. With one gateway it need not be named.
        """
        attached = [
            t for t in getattr(self.controller, "transports", None) or ()
            if str(getattr(t, "kind", "rf") or "rf") == "rf"
        ]
        networks = getattr(self.controller, "network_repository", None)
        if network_id:
            network = networks.get_by_id(str(network_id)) if networks else None
            if network is None:
                return {"error": f"unknown network {network_id!r}"}
            transport = self.controller.transport_for_network(network.id)
            if transport not in attached:
                return {"error": f"network {network.name!r} has no gateway attached"}
            return {"transport": transport, "network": network}
        if len(attached) > 1:
            return {"error": "several gateways are attached, choose the network"}
        transport = attached[0] if attached else getattr(self.controller, "transport", None)
        bound_to = getattr(transport, "network_id", None)
        return {
            "transport": transport,
            "network": networks.get_by_id(str(bound_to)) if networks and bound_to else None,
        }

    def _devices_of(self, network, target_macs: Optional[Iterable[str]]) -> list:
        """The known devices of ``network`` (``None`` = of all) among ``target_macs``."""
        return [
            dev for dev in map(self.controller.getDeviceFromAddress, self._resolve_targets(target_macs))
            if network is None or getattr(dev, "network_id", None) in (None, "", network.id)
        ]

    def _refusal(self, network, devices, transport, current, *, new, old=None, on_wait=None) -> Optional[str]:
        """Why the gateway must not go to ``new`` (and look at ``old`` before)."""
        if network is not None:
            others = self.controller.network_repository.list()
            taken = occupants_of(others, new, exclude_network_id=network.id)
            if taken:
                return f"the channel is used by network {format_occupants(taken)}"
            taken = occupants_of(others, old, exclude_network_id=network.id)
            if taken:
                return (
                    f"the old settings are those of network {format_occupants(taken)}. "
                    "Its own gateway reaches these devices: move them to the other network in the device list"
                )
        if _rf_equal(current, new) or _rf_equal(current, old):
            return None
        # The gateway leaves its present channel. Whoever is on it is not told.
        here = devices_on_channel(
            self.controller, [d.addr for d in devices if getattr(d, "link_online", False)], transport,
            passes=1, first_answer_wait=getattr(self.controller, "_first_answer_wait_s", None), on_wait=on_wait,
        )
        staying = [d for d in devices if str(d.addr).upper() in here]
        if not staying:
            return None
        return (
            f"{len(staying)} device(s) are on the gateway's present channel and would stay behind. "
            "Change the channel of the network in the Network Manager, that takes them along"
        )

    def _settings_changed(self, network, transport, rf_config: dict) -> None:
        """Keep the network's settings the same as those of its gateway."""
        migration = getattr(self.controller, "rf_migration_service", None)
        if migration is None:
            return
        if network is not None and not _rf_equal(network.rf_config, rf_config):
            migration.note_new_settings(network, rf_config)

    def _check_all(self, network, transport, devices, rf_config, *, on_wait, on_found) -> list[str]:
        """Return who does not answer on the new channel, and show that."""
        if network is not None:
            # A re-enumerated USB gateway comes back as a new transport object.
            transport = self.controller.transport_for_network(network.id) or transport
        heard = devices_on_channel(
            self.controller, [d.addr for d in devices], transport, on_wait=on_wait, on_found=on_found)
        for dev in devices:
            if str(dev.addr).upper() in heard:
                dev.last_known_rf_config = dict(rf_config)
            else:
                dev.mark_offline(reason="No answer with the new settings")
        bind_service = getattr(self.controller, "gateway_bind_service", None)
        ident = getattr(transport, "ident_mac", None)
        if bind_service is not None and ident:
            bind_service.re_evaluate(ident)
        return sorted(str(d.addr).upper() for d in devices if str(d.addr).upper() not in heard)

    def _resolve_targets(self, target_macs: Optional[Iterable[str]]) -> list[str]:
        """Resolve the operator-supplied MAC list (or "all known") into a
        de-duplicated list of uppercase 12-char MACs that actually exist
        in the device repository.

        ``None`` / empty input falls back to every device in the repo.
        Unknown MACs are dropped silently — the wizard pre-populates from
        the repo so this should not happen in practice, but defensive
        filtering keeps the per-device result table honest.
        """
        repo_macs = {
            str(getattr(d, "addr", "") or "").upper()
            for d in self.controller.device_repository.list()
            if getattr(d, "addr", "")
        }
        if not target_macs:
            return sorted(repo_macs)
        out: list[str] = []
        for mac in target_macs:
            m = str(mac or "").strip().upper()
            if len(m) == 12 and m in repo_macs:
                out.append(m)
        # Preserve operator order; de-dupe.
        seen: set[str] = set()
        unique: list[str] = []
        for m in out:
            if m not in seen:
                unique.append(m)
                seen.add(m)
        return unique

    # ---- Case A: Re-pair --------------------------------------------------

    def case_a_re_pair(
        self,
        *,
        target_macs: Optional[Iterable[str]] = None,
        run_discover: bool = True,
        progress_cb=None,
    ) -> dict:
        """Re-pair known devices to the currently-attached gateway.

        Triggers a Discovery sweep on group=0 first (so the host's
        device_repository carries fresh online flags / RF telemetry)
        and then sends an explicit ``OPC_SET_GROUP`` per target, using
        the persisted ``device.groupId``. The receiving WLED calls
        ``learnMasterFromSender(persistIfEnabled=true)`` on every
        SET_GROUP frame, which re-binds it to this gateway.

        ``run_discover=False`` skips the discovery step (useful in
        tests where the device is mocked online already).
        """
        targets = self._resolve_targets(target_macs)
        result = {
            "ok": True,
            "case": "A",
            "stage": "starting",
            "per_device": [],
            "stranded": [],
            "summary": {"requested": len(targets), "succeeded": 0, "failed": 0},
        }
        if not targets:
            result["stage"] = "no-targets"
            return result

        # Phase 1 — Discover (best-effort; failure does not abort).
        if run_discover and self.discovery_service is not None:
            self._emit_progress(progress_cb, stage="discover", index=0, total=len(targets))
            try:
                self.discovery_service.discover_devices(group_filter=0)
            except Exception:
                logger.exception("onboarding case_a: discover_devices raised")

        # Phase 2 — per-device SET_GROUP.
        result["stage"] = "set-group"
        for idx, mac in enumerate(targets):
            self._emit_progress(progress_cb, stage="set-group", index=idx, total=len(targets), mac=mac)
            dev = self.controller.getDeviceFromAddress(mac)
            if dev is None:
                result["per_device"].append({"mac": mac, "status": "missing"})
                result["summary"]["failed"] += 1
                continue
            try:
                ok = bool(self.controller.setNodeGroupId(dev, forceSet=True, wait_for_ack=True))
            except Exception:
                logger.exception("onboarding case_a: setNodeGroupId raised for %s", mac)
                ok = False
            if ok:
                result["per_device"].append({"mac": mac, "status": "paired"})
                result["summary"]["succeeded"] += 1
            else:
                result["per_device"].append({"mac": mac, "status": "no_ack"})
                result["summary"]["failed"] += 1
                result["stranded"].append(mac)

        result["stage"] = "done"
        result["ok"] = result["summary"]["failed"] == 0
        return result

    # ---- Case B: Migrate to new settings ----------------------------------

    def case_b_migrate(
        self,
        *,
        old_rf_config: dict,
        new_rf_config: dict,
        network_id: Optional[str] = None,
        target_macs: Optional[Iterable[str]] = None,
        progress_cb=None,
        on_wait=None,
    ) -> dict:
        """Fetch devices that are still on earlier settings.

        The gateway of the network goes to the OLD settings for a moment,
        tells every device of the network it finds there the NEW ones, and
        then takes them on itself for good.

        ``result["stranded"]``: devices of the network that do not answer with
        the new settings at the end, whatever the reason.
        ``result["unknown"]``: devices that answered with the old settings but
        are not in this network. They are left alone. Only a network without
        any device takes what it finds.
        """
        gateway = self.gateway_service
        result = {
            "ok": False,
            "case": "B",
            "stage": "starting",
            "per_device": [],
            "stranded": [],
            "unknown": [],
            "summary": {"requested": 0, "discovered": 0, "pushed_ok": 0, "pushed_fail": 0},
        }

        def stop(stage: str, error: str) -> dict:
            result["stage"], result["error"] = stage, error
            return result

        chosen = self.gateway_of(network_id)
        if "error" in chosen:
            return stop("validate", chosen["error"])
        network, transport = chosen["network"], chosen["transport"]
        devices = self._devices_of(network, target_macs)
        elsewhere = {
            str(d.addr).upper() for d in self.controller.device_repository.list()
        } - {str(d.addr).upper() for d in devices}
        result["summary"]["requested"] = len(devices)

        self._emit_progress(progress_cb, stage="pre-check", index=0, total=6)
        now = gateway.query_gateway_rf_config(transport=transport)
        if not now.get("ok"):
            return stop("validate", "the gateway does not answer")
        current = now["rf_config"]
        refusal = self._refusal(
            network, devices, transport, current, old=old_rf_config, new=new_rf_config, on_wait=on_wait)
        if refusal:
            return stop("validate", refusal)

        # Phase 1 — Volatile gateway switch to OLD settings.
        self._emit_progress(progress_cb, stage="gw-volatile-old", index=1, total=6)
        result["stage"] = "gw-volatile-old"
        gateway.set_off_channel(transport, not _rf_equal(old_rf_config, current))
        moved_for_good = False
        try:
            gw_old = gateway.set_gateway_rf_config(old_rf_config, persist=False, transport=transport)
            if not gw_old.get("ok"):
                return stop(
                    "gw-volatile-old-failed",
                    "gateway volatile-switch to old settings failed: "
                    f"{gw_old.get('reason_name') or gw_old.get('error')}",
                )

            # Phase 2 — Who is there. Every node answers, whatever its group.
            result["stage"] = "discover-old"
            on_present_channel = _rf_equal(old_rf_config, current)
            here = ready_to_move(
                self.controller, devices,
                [d.addr for d in devices if on_present_channel or not getattr(d, "link_online", False)],
                transport, on_wait=on_wait,
                on_found=lambda found, wanted: self._emit_progress(
                    progress_cb, stage="discover-old", index=2, total=6, found=found, wanted=wanted),
            )
            wanted = {str(d.addr).upper() for d in devices}
            if not devices:
                wanted = here - elsewhere
                devices = [d for d in map(self.controller.getDeviceFromAddress, sorted(wanted)) if d is not None]
                greet(self.controller, devices)
            result["summary"]["discovered"] = len(here)
            result["unknown"] = sorted(here - wanted)

            # Phase 3 — Per-node OPC_RF_CONFIG push.
            result["stage"] = "push"
            for mac in sorted(here & wanted):
                self._emit_progress(progress_cb, stage="push", index=3, total=6, mac=mac)
                try:
                    push = gateway.set_node_rf_config(mac, new_rf_config, transport=transport, on_wait=on_wait)
                except Exception:
                    logger.exception("onboarding case_b: set_node_rf_config raised for %s", mac)
                    push = {"ok": False, "error": "exception"}
                if push.get("ok"):
                    result["per_device"].append({"mac": mac, "status": "pushed"})
                    result["summary"]["pushed_ok"] += 1
                else:
                    result["per_device"].append({
                        "mac": mac,
                        "status": "push_failed",
                        "ack_status": push.get("ack_status"),
                        "error": push.get("error"),
                    })
                    result["summary"]["pushed_fail"] += 1

            # Phase 4 — The gateway takes the NEW settings and restarts.
            self._emit_progress(progress_cb, stage="gw-persist-new", index=4, total=6)
            result["stage"] = "gw-persist-new"
            gw_new = gateway.set_gateway_rf_config(new_rf_config, persist=True, transport=transport)
            if not gw_new.get("ok"):
                return stop(
                    "gw-persist-new-failed",
                    "gateway persist-switch to new settings failed: "
                    f"{gw_new.get('reason_name') or gw_new.get('error')}",
                )
            moved_for_good = True
            self._settings_changed(network, transport, new_rf_config)
        finally:
            if not moved_for_good:
                # Not left behind on the old channel, where nobody expects it.
                try:
                    gateway.set_gateway_rf_config(current, persist=False, transport=transport)
                except Exception:
                    logger.exception("onboarding case_b: the gateway stays on the old settings")
            gateway.set_off_channel(transport, False)

        # Phase 5 — Wait for the gateway to come back, then ask everybody.
        self._emit_progress(progress_cb, stage="wait-reboot", index=5, total=6)
        result["stage"] = "wait-reboot"
        wait_for_restart(_REBOOT_WAIT_S, on_wait, transport)
        result["stranded"] = self._check_all(
            network, transport, devices, new_rf_config, on_wait=on_wait,
            on_found=lambda found, wanted: self._emit_progress(
                progress_cb, stage="verification", index=6, total=6, found=found, wanted=wanted),
        )
        for mac in set(result["unknown"]) - elsewhere:
            # New in the list since this search, and out of reach again.
            self.controller.getDeviceFromAddress(mac).mark_offline(reason="Is on other settings")
        for entry in result["per_device"]:
            if entry["mac"] not in result["stranded"]:
                count_as_moved(entry, result["summary"])
            elif entry["status"] == "pushed":
                entry["status"] = "stranded"

        result["stage"] = "done"
        result["ok"] = (
            result["summary"]["pushed_fail"] == 0
            and not result["stranded"]
        )
        return result

    # ---- Case C: Gateway -> device settings -------------------------------

    def case_c_align_gateway(
        self,
        *,
        device_rf_config: dict,
        network_id: Optional[str] = None,
        progress_cb=None,
        on_wait=None,
    ) -> dict:
        """Gateway-only switch to the device-side settings.

        Used when the operator wants to keep all nodes on their current
        settings and just bring the gateway, and with it its network, in
        line. The devices are told nothing.
        """
        gateway = self.gateway_service
        result = {
            "ok": False,
            "case": "C",
            "stage": "starting",
            "per_device": [],
            "stranded": [],
            "summary": {},
        }

        def stop(stage: str, error: str) -> dict:
            result["stage"], result["error"] = stage, error
            return result

        chosen = self.gateway_of(network_id)
        if "error" in chosen:
            return stop("validate", chosen["error"])
        network, transport = chosen["network"], chosen["transport"]
        devices = self._devices_of(network, None)
        self._emit_progress(progress_cb, stage="pre-check", index=0, total=3)
        now = gateway.query_gateway_rf_config(transport=transport)
        if not now.get("ok"):
            return stop("validate", "the gateway does not answer")
        refusal = self._refusal(
            network, devices, transport, now["rf_config"], new=device_rf_config, on_wait=on_wait)
        if refusal:
            return stop("validate", refusal)

        self._emit_progress(progress_cb, stage="gw-persist", index=1, total=3)
        result["stage"] = "gw-persist"
        gw = gateway.set_gateway_rf_config(device_rf_config, persist=True, transport=transport)
        if not gw.get("ok"):
            return stop(
                "gw-persist-failed",
                f"gateway persist-switch failed: {gw.get('reason_name') or gw.get('error')}",
            )
        self._settings_changed(network, transport, device_rf_config)

        self._emit_progress(progress_cb, stage="wait-reboot", index=2, total=3)
        result["stage"] = "wait-reboot"
        wait_for_restart(_REBOOT_WAIT_S, on_wait, transport)
        result["stranded"] = self._check_all(
            network, transport, devices, device_rf_config, on_wait=on_wait,
            on_found=lambda found, wanted: self._emit_progress(
                progress_cb, stage="verification", index=3, total=3, found=found, wanted=wanted),
        )
        result["summary"]["discovered"] = len(devices) - len(result["stranded"])

        result["stage"] = "done"
        result["ok"] = True
        return result

    # ---- progress shim ----------------------------------------------------

    @staticmethod
    def _emit_progress(progress_cb, **fields) -> None:
        if progress_cb is None:
            return
        try:
            progress_cb(dict(fields))
        except Exception:
            # swallow-ok: progress is best-effort; a misbehaving
            # callback never aborts the migration.
            logger.debug("onboarding progress_cb raised", exc_info=True)
