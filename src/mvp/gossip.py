import asyncio
import random
import socket
import time
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, Field

from .config import (
    API_KEY_HEADER_NAME,
    DISCOVERY_HOST,
    GOSSIP_BOOTSTRAP_TIMEOUT_SEC,
    GOSSIP_FIRE_FORGET_TIMEOUT_SEC,
    GOSSIP_HTTP_CLIENT_TIMEOUT_SEC,
    GOSSIP_INITIAL_SCAN_CHANCE,
    GOSSIP_INITIAL_SCAN_WINDOW_SEC,
    GOSSIP_LEAVE_TIMEOUT_SEC,
    GOSSIP_LOOP_SLEEP_SEC,
    GOSSIP_REAPER_SLEEP_SEC,
    GOSSIP_STEADY_SCAN_CHANCE,
    GOSSIP_TOMBSTONE_TTL_SEC,
    MESH_PROTOCOL_VERSION,
    PORT_RANGE,
    REAPER_PATIENCE,
    SECRET_TOKEN,
    SEED_PEERS,
)


class TombstoneRecord(BaseModel):
    deleted_at: float
    heartbeat: int = 0


class InstanceState(BaseModel):
    base_url: str
    instance_url: str = ""
    contract_id: str = ""
    contract: Dict[str, Any]
    heartbeat: int
    local_updated_at: float
    active_requests: int = 0
    status: str = "active"


class GossipPayload(BaseModel):
    sender_id: str
    registry: Dict[str, InstanceState]
    tombstones: Dict[str, TombstoneRecord] = Field(default_factory=dict)


class GossipMesh:
    """
    Two-tier Gossip Mesh:
      - Lower level (`registry` / `/network`): tracks every distinct physical replica (`instance_id`,
        direct `instance_url`, `contract_id`, `active_requests`, `heartbeat`) for KEDA & replica routing.
      - Anti-entropy: push-pull `/_gossip` exchanges both live `registry` and `tombstones`, achieving
        single-RTT convergence on scale-out and preventing zombie rumor resurrection on scale-in.
    """

    def __init__(
        self,
        instance_id: str,
        base_url: str,
        instance_url: Optional[str] = None,
        contract_id: str = "",
        port_range: tuple = PORT_RANGE,
        on_registry_change: Optional[Callable[[Dict[str, InstanceState]], Any]] = None,
    ):
        self.instance_id = instance_id
        self.base_url = base_url.rstrip("/")
        self.instance_url = (instance_url or base_url).rstrip("/")
        self.contract_id = contract_id
        self.port_range = port_range
        self.registry: Dict[str, InstanceState] = {}
        self.tombstones: Dict[str, TombstoneRecord] = {}
        self.http_client = httpx.AsyncClient(timeout=GOSSIP_HTTP_CLIENT_TIMEOUT_SEC)
        self.started_at = time.time()
        self.on_registry_change = on_registry_change

    def _notify_topology_change(self) -> None:
        if not self.on_registry_change:
            return
        try:
            res = self.on_registry_change(self.registry)
            if asyncio.iscoroutine(res):
                asyncio.create_task(res)
        except Exception:
            pass

    def get_active_tombstones(self) -> Dict[str, TombstoneRecord]:
        now = time.time()
        expired = [k for k, v in self.tombstones.items() if (now - v.deleted_at) >= GOSSIP_TOMBSTONE_TTL_SEC]
        for k in expired:
            self.tombstones.pop(k, None)
        return dict(self.tombstones)

    async def leave_network(self):
        """Оповещает сеть о завершении инстанса через TombstoneRecord."""
        now = time.time()
        final_hb = 1
        if self.instance_id in self.registry:
            self.registry[self.instance_id].heartbeat += 1
            self.registry[self.instance_id].status = "dead"
            final_hb = self.registry[self.instance_id].heartbeat
            self._notify_topology_change()

        self.tombstones[self.instance_id] = TombstoneRecord(deleted_at=now, heartbeat=final_hb)

        payload_json = GossipPayload(
            sender_id=self.instance_id,
            registry=self.registry,
            tombstones=self.get_active_tombstones(),
        ).model_dump_json()

        headers = {
            "X-Mesh-Version": MESH_PROTOCOL_VERSION,
            "Content-Type": "application/json",
            API_KEY_HEADER_NAME: SECRET_TOKEN,
        }

        peer_urls = set()
        for i_id, state in self.registry.items():
            if i_id == self.instance_id:
                continue
            target = (state.instance_url or state.base_url).rstrip("/")
            if target and target != self.instance_url:
                peer_urls.add(target)

        if peer_urls:
            async with httpx.AsyncClient() as client:
                tasks = [
                    client.post(f"{url}/_gossip", content=payload_json, headers=headers, timeout=GOSSIP_LEAVE_TIMEOUT_SEC)
                    for url in peer_urls
                ]
                await asyncio.gather(*tasks, return_exceptions=True)

    def _update_self_state(self, local_contract: Dict[str, Any], active_requests: int = 0):
        now = time.time()
        self.tombstones.pop(self.instance_id, None)
        is_new = self.instance_id not in self.registry
        if is_new:
            self.registry[self.instance_id] = InstanceState(
                base_url=self.base_url,
                instance_url=self.instance_url,
                contract_id=self.contract_id,
                contract=local_contract,
                heartbeat=1,
                local_updated_at=now,
                active_requests=max(0, int(active_requests)),
                status="active",
            )
            self._notify_topology_change()
        else:
            self_state = self.registry[self.instance_id]
            self_state.base_url = self.base_url
            self_state.instance_url = self.instance_url
            self_state.contract_id = self.contract_id
            self_state.contract = local_contract
            self_state.heartbeat += 1
            self_state.local_updated_at = now
            self_state.active_requests = max(0, int(active_requests))
            self_state.status = "active"

    def _discover_seed_targets(self) -> List[str]:
        """Раскрывает SEED_PEERS/SEED_URLS вместе со всеми IP-адресами Kubernetes Headless Services."""
        targets: List[str] = []
        seen: set[str] = set()

        for seed_url in SEED_PEERS:
            clean = seed_url.rstrip("/")
            if clean and clean != self.instance_url and clean not in seen:
                seen.add(clean)
                targets.append(clean)

            try:
                parsed = urlsplit(clean)
                host = parsed.hostname
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                if host and not host.replace(".", "").isdigit() and host != "localhost":
                    infos = socket.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
                    for info in infos:
                        ip_addr = info[4][0]
                        ep_url = urlunsplit((parsed.scheme or "http", f"{ip_addr}:{port}", "", "", "")).rstrip("/")
                        if ep_url != self.instance_url and ep_url not in seen:
                            seen.add(ep_url)
                            targets.append(ep_url)
            except Exception:
                pass

        return targets

    async def _exchange_gossip(
        self,
        target_base_url: str,
        payload_json: str,
        headers: Dict[str, str],
        timeout: float = GOSSIP_BOOTSTRAP_TIMEOUT_SEC,
    ) -> bool:
        try:
            resp = await self.http_client.post(
                f"{target_base_url.rstrip('/')}/_gossip",
                content=payload_json,
                headers=headers,
                timeout=timeout,
            )
            if resp.status_code == 200:
                try:
                    body = resp.json()
                except Exception:
                    body = None
                if isinstance(body, dict) and isinstance(body.get("registry"), dict):
                    inc_reg: Dict[str, InstanceState] = {}
                    for k, v in body["registry"].items():
                        if isinstance(v, dict):
                            try:
                                inc_reg[k] = InstanceState.model_validate(v)
                            except Exception:
                                pass
                    inc_tombs: Dict[str, TombstoneRecord] = {}
                    raw_tombs = body.get("tombstones")
                    if isinstance(raw_tombs, dict):
                        for k, v in raw_tombs.items():
                            if isinstance(v, dict):
                                try:
                                    inc_tombs[k] = TombstoneRecord.model_validate(v)
                                except Exception:
                                    pass
                    self.merge_registry(inc_reg, incoming_tombstones=inc_tombs)
                return True
        except Exception:
            pass
        return False

    async def bootstrap(
        self,
        get_local_contract_func: Callable[[], Dict[str, Any]],
        get_load_func: Optional[Callable[[], int]] = None,
    ):
        print(f"[{self.instance_id}] Bootstrapping (Mesh v{MESH_PROTOCOL_VERSION}, url={self.instance_url}, contract={self.contract_id})...")
        headers = {
            "X-Mesh-Version": MESH_PROTOCOL_VERSION,
            "Content-Type": "application/json",
            API_KEY_HEADER_NAME: SECRET_TOKEN,
        }

        cur_load = get_load_func() if get_load_func else 0
        self._update_self_state(get_local_contract_func(), active_requests=cur_load)
        payload_json = GossipPayload(
            sender_id=self.instance_id,
            registry=self.registry,
            tombstones=self.get_active_tombstones(),
        ).model_dump_json()

        seed_targets = self._discover_seed_targets()
        if seed_targets:
            results = await asyncio.gather(
                *[self._exchange_gossip(target, payload_json, headers, timeout=GOSSIP_BOOTSTRAP_TIMEOUT_SEC) for target in seed_targets],
                return_exceptions=True,
            )
            joined = sum(1 for r in results if r is True)
            if joined:
                print(f"[{self.instance_id}] Joined mesh via {joined}/{len(seed_targets)} seed endpoint(s); active instances={len(self.registry)}")
            return

        for port in range(self.port_range[0], self.port_range[1]):
            candidate = f"http://{DISCOVERY_HOST}:{port}"
            if candidate == self.instance_url or f":{port}" in self.instance_url:
                continue
            ok = await self._exchange_gossip(candidate, payload_json, headers, timeout=GOSSIP_BOOTSTRAP_TIMEOUT_SEC)
            if ok:
                print(f"[{self.instance_id}] Seed found at port {port} and successfully joined!")
                return

    def merge_registry(
        self,
        incoming_registry: Dict[str, InstanceState],
        incoming_tombstones: Optional[Dict[str, TombstoneRecord]] = None,
    ):
        current_time = time.time()
        topology_changed = False

        if incoming_tombstones:
            for dead_id, inc_tomb in incoming_tombstones.items():
                if dead_id == self.instance_id:
                    continue
                if (current_time - inc_tomb.deleted_at) >= GOSSIP_TOMBSTONE_TTL_SEC:
                    continue
                prev_tomb = self.tombstones.get(dead_id)
                if prev_tomb is None or inc_tomb.heartbeat >= prev_tomb.heartbeat:
                    self.tombstones[dead_id] = TombstoneRecord(
                        deleted_at=min(current_time, max(inc_tomb.deleted_at, current_time - GOSSIP_TOMBSTONE_TTL_SEC + 5.0)),
                        heartbeat=inc_tomb.heartbeat,
                    )
                existing_live = self.registry.get(dead_id)
                if existing_live is not None and existing_live.heartbeat <= self.tombstones[dead_id].heartbeat:
                    self.registry.pop(dead_id, None)
                    topology_changed = True

        for i_id, inc_state in incoming_registry.items():
            if i_id == self.instance_id:
                continue

            if getattr(inc_state, "status", "active") == "dead":
                prev_t = self.tombstones.get(i_id)
                hb = max(inc_state.heartbeat, prev_t.heartbeat if prev_t else 0)
                self.tombstones[i_id] = TombstoneRecord(deleted_at=current_time, heartbeat=hb)
                if self.registry.pop(i_id, None) is not None:
                    topology_changed = True
                continue

            tomb = self.tombstones.get(i_id)
            if tomb is not None:
                if (current_time - tomb.deleted_at) < GOSSIP_TOMBSTONE_TTL_SEC and inc_state.heartbeat <= tomb.heartbeat:
                    continue
                if inc_state.heartbeat > tomb.heartbeat:
                    self.tombstones.pop(i_id, None)

            if not inc_state.instance_url:
                inc_state.instance_url = inc_state.base_url

            if i_id not in self.registry:
                cloned = inc_state.model_copy(deep=True)
                cloned.local_updated_at = current_time
                self.registry[i_id] = cloned
                topology_changed = True
            elif inc_state.heartbeat > self.registry[i_id].heartbeat:
                prev_url = self.registry[i_id].instance_url or self.registry[i_id].base_url
                prev_status = self.registry[i_id].status
                cloned = inc_state.model_copy(deep=True)
                cloned.local_updated_at = current_time
                self.registry[i_id] = cloned
                if (cloned.instance_url or cloned.base_url) != prev_url or cloned.status != prev_status:
                    topology_changed = True

        if topology_changed:
            self._notify_topology_change()

    async def gossip_loop(
        self,
        get_local_contract_func: Callable[[], Dict[str, Any]],
        get_load_func: Optional[Callable[[], int]] = None,
    ):
        headers = {
            "X-Mesh-Version": MESH_PROTOCOL_VERSION,
            "Content-Type": "application/json",
            API_KEY_HEADER_NAME: SECRET_TOKEN,
        }

        def fire_exchange(target_base_url: str, payload_str: str):
            asyncio.create_task(
                self._exchange_gossip(
                    target_base_url,
                    payload_str,
                    headers,
                    timeout=max(GOSSIP_FIRE_FORGET_TIMEOUT_SEC, 1.2),
                )
            )

        tick = 0
        sleep_sec = max(GOSSIP_LOOP_SLEEP_SEC, 3.0) if SEED_PEERS else GOSSIP_LOOP_SLEEP_SEC
        while True:
            await asyncio.sleep(sleep_sec)
            tick += 1
            try:
                cur_load = get_load_func() if get_load_func else 0
                self._update_self_state(get_local_contract_func(), active_requests=cur_load)
            except Exception as e:
                print(f"[{self.instance_id}] Error generating contract: {e}")
                continue

            payload_json = GossipPayload(
                sender_id=self.instance_id,
                registry=self.registry,
                tombstones=self.get_active_tombstones(),
            ).model_dump_json()

            known_instance_urls = {
                (st.instance_url or st.base_url).rstrip("/")
                for st in self.registry.values()
                if getattr(st, "status", "active") != "dead"
            }

            if SEED_PEERS:
                if tick <= 3 or (tick % 3 == 0) or len(self.registry) <= 1:
                    discovered = self._discover_seed_targets()
                    unseen_pod_targets = [
                        u for u in discovered
                        if u not in known_instance_urls and any(ch.isdigit() for ch in u.split("://")[-1].split(":")[0])
                    ]
                    if unseen_pod_targets:
                        for target in unseen_pod_targets:
                            fire_exchange(target, payload_json)
                    elif len(self.registry) <= 1 and discovered:
                        fire_exchange(random.choice(discovered), payload_json)
            else:
                time_alive = time.time() - self.started_at
                scan_chance = (
                    GOSSIP_INITIAL_SCAN_CHANCE
                    if time_alive < GOSSIP_INITIAL_SCAN_WINDOW_SEC
                    else GOSSIP_STEADY_SCAN_CHANCE
                )
                if random.random() < scan_chance:
                    for port in range(self.port_range[0], self.port_range[1]):
                        candidate = f"http://{DISCOVERY_HOST}:{port}"
                        if candidate == self.instance_url or f":{port}" in self.instance_url:
                            continue
                        if any(f":{port}" in u for u in known_instance_urls):
                            continue
                        fire_exchange(candidate, payload_json)

            peers = [i_id for i_id in self.registry.keys() if i_id != self.instance_id]
            if peers:
                target_id = random.choice(peers)
                st = self.registry.get(target_id)
                if st is not None:
                    peer_url = (st.instance_url or st.base_url).rstrip("/")
                    if peer_url and peer_url != self.instance_url:
                        fire_exchange(peer_url, payload_json)

    async def reaper_loop(self):
        while True:
            await asyncio.sleep(GOSSIP_REAPER_SLEEP_SEC)
            now = time.time()
            self.get_active_tombstones()
            dead_nodes: List[tuple[str, int]] = []
            for i_id, state in list(self.registry.items()):
                if i_id == self.instance_id:
                    continue
                if getattr(state, "status", "active") == "dead" or (now - state.local_updated_at > REAPER_PATIENCE):
                    dead_nodes.append((i_id, state.heartbeat))

            for d_id, d_hb in dead_nodes:
                self.tombstones[d_id] = TombstoneRecord(deleted_at=now, heartbeat=d_hb)
                self.registry.pop(d_id, None)
            if dead_nodes:
                self._notify_topology_change()
