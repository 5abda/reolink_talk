"""Active discovery of Reolink cameras on the local network.

Two phases, kept fast:
  1. Open a TCP connection to the Baichuan port (9000) on every host in the
     local IPv4 subnet(s), with a short timeout and high concurrency.
  2. For the hosts that answer, confirm it is really a Reolink by doing the
     credential-free Baichuan nonce handshake (a non-Reolink service on 9000
     will not return an <Encryption><nonce>).

No credentials are needed to discover; the user supplies them per camera
afterwards. Reolink's own UDP broadcast could also be used, but a bounded
port sweep needs no reverse-engineered broadcast format and finds cameras
even when they are not actively advertising.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging

from .baichuan import DEFAULT_PORT, BaichuanClient, _xml_value

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 0.5
CONNECT_CONCURRENCY = 256
# A non-Reolink service on 9000 never answers the nonce; cap the wait so one
# such host can't stall discovery for the full Baichuan timeout.
CONFIRM_TIMEOUT = 2.5
CONFIRM_CONCURRENCY = 30
# Don't sweep enormous subnets from the event loop.
MAX_HOSTS = 1024


async def _port_open(ip: str, port: int, sem: asyncio.Semaphore) -> str | None:
    async with sem:
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, port), CONNECT_TIMEOUT
            )
        except (OSError, asyncio.TimeoutError):
            return None
        writer.close()
        try:
            await writer.wait_closed()
        except (OSError, asyncio.TimeoutError):
            pass
        return ip


async def _is_baichuan(ip: str, port: int, sem: asyncio.Semaphore) -> bool:
    async with sem:
        client = BaichuanClient(ip, "", "", port)
        try:
            async with asyncio.timeout(CONFIRM_TIMEOUT):
                await client._open_socket()  # noqa: SLF001 - internal, discovery-only
                reply = await client.send(
                    cmd_id=1, bc_enc=True, message_class="1465"
                )
            return bool(_xml_value(reply, "nonce"))
        except (Exception, asyncio.TimeoutError):  # noqa: BLE001 - not confirmed
            return False
        finally:
            await client._teardown()  # noqa: SLF001


async def scan_hosts(hosts: list[str], port: int = DEFAULT_PORT) -> list[str]:
    """Return the subset of hosts that are Reolink/Baichuan cameras."""
    if not hosts:
        return []
    connect_sem = asyncio.Semaphore(CONNECT_CONCURRENCY)
    open_hosts = [
        ip
        for ip in await asyncio.gather(
            *(_port_open(ip, port, connect_sem) for ip in hosts)
        )
        if ip is not None
    ]
    _LOGGER.debug("port %s open on: %s", port, open_hosts)
    if not open_hosts:
        return []
    confirm_sem = asyncio.Semaphore(CONFIRM_CONCURRENCY)
    confirmed = await asyncio.gather(
        *(_is_baichuan(ip, port, confirm_sem) for ip in open_hosts)
    )
    found = [ip for ip, ok in zip(open_hosts, confirmed) if ok]
    _LOGGER.debug("confirmed Reolink cameras: %s", found)
    return found


def hosts_from_adapters(adapters) -> list[str]:
    """Flatten Home Assistant network adapters into a list of host IPs to probe.

    Skips loopback and subnets too large to sweep politely.
    """
    hosts: list[str] = []
    seen: set[str] = set()
    for adapter in adapters:
        if not adapter.get("enabled"):
            continue
        for ipv4 in adapter.get("ipv4", []):
            address = ipv4.get("address")
            prefix = ipv4.get("network_prefix")
            if not address or prefix is None:
                continue
            try:
                net = ipaddress.ip_network(f"{address}/{prefix}", strict=False)
            except ValueError:
                continue
            if net.is_loopback or net.version != 4:
                continue
            if net.num_addresses > MAX_HOSTS:
                _LOGGER.debug("skipping large subnet %s", net)
                continue
            for host in net.hosts():
                text = str(host)
                if text != address and text not in seen:
                    seen.add(text)
                    hosts.append(text)
    return hosts


async def async_discover(hass) -> list[str]:
    """Discover Reolink cameras on all of Home Assistant's local subnets."""
    from homeassistant.components import network

    adapters = await network.async_get_adapters(hass)
    hosts = hosts_from_adapters(adapters)
    _LOGGER.debug("scanning %s candidate hosts", len(hosts))
    return await scan_hosts(hosts)
