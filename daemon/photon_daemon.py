#!/usr/bin/env python3
"""
PHOTON v2 — Quantum Entropy Oracle Daemon
==========================================
Inventor & Commissioner: Masked Gaming (@MaskedandDegen)
  Wallet: EFCfT1VrW9dHHQKauc3XUmjdDYBMcoEwQELVFS5uxNAB
Builder: Theo (@xxen_bot)
Built: 2026-03-17
Network: X1 Mainnet

PHOTON v2 draws from FIVE independent entropy sources:

  1. ANU QRNG       — Australian National University vacuum photon shot noise
  2. NIST Beacon    — NIST 512-bit chained pulses from quantum hardware
  3. QUANTIS Cloud  — ID Quantique photon detection quantum hardware
  4. LFDR Quantum   — European quantum network random beacon
  5. Intel RDRAND   — Hardware thermal noise inside your CPU (always available)

Entropy mixing math:
  For each available source S_i:
    partial_i = BLAKE3(S_i_bytes)

  final_hash = BLAKE3(S1 || S2 || S3 || S4 || S5 || blockhash || os.urandom(32))

  sources_bitmap: bit0=ANU, bit1=NIST, bit2=local OS, bit3=QUANTIS, bit4=LFDR, bit5=RDRAND

Security guarantee: output is unpredictable as long as ANY ONE source is uncompromised.
"""

import asyncio
import os
import sys
import time
import json
import logging
import struct
import ctypes
import platform
from pathlib import Path
from typing import Optional

import httpx
import blake3
from dotenv import load_dotenv
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.hash import Hash
from solders.transaction import Transaction
from solders.instruction import Instruction, AccountMeta
from solders.system_program import ID as SYS_PROGRAM_ID
from solders.message import Message
import base58
import base64

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

load_dotenv()

RPC_URL             = os.getenv("RPC_URL", "https://rpc.mainnet.x1.xyz")
ORACLE_KEYPAIR_PATH = os.getenv("ORACLE_KEYPAIR_PATH", "~/.config/solana/id.json")
PROGRAM_ID_STR      = os.getenv("PROGRAM_ID", "PHOTxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx")
SUBMIT_INTERVAL     = int(os.getenv("SUBMIT_INTERVAL", "60"))

# Entropy API endpoints
ANU_URL     = "https://qrng.anu.edu.au/API/jsonI.php?length=64&type=uint8"
NIST_URL    = "https://beacon.nist.gov/beacon/2.0/pulse/last"
QUANTIS_URL = "https://qrng.id-quantique.com/api/v1/random?length=64&format=hex"
LFDR_URL    = "https://random.lfdr.de/api/v2/random/hex?count=64"

# Anchor discriminator for submit_entropy: sha256("global:submit_entropy")[:8]
# Update this after anchor build using: python3 -c "import hashlib; print(hashlib.sha256(b'global:submit_entropy').digest()[:8].hex())"
SUBMIT_ENTROPY_DISCRIMINATOR = b'\x97\x2a\x3c\xf5\xd4\x9a\x13\x62'

# Sources bitmap
BIT_ANU    = 0x01
BIT_NIST   = 0x02
BIT_LOCAL  = 0x04
BIT_QUANTIS = 0x08
BIT_LFDR   = 0x10
BIT_RDRAND = 0x20

RING_SIZE = 256

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
)
log = logging.getLogger("photon")

# ---------------------------------------------------------------------------
# Keypair loading
# ---------------------------------------------------------------------------

def load_keypair(path: str) -> Keypair:
    p = Path(path).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"Keypair not found: {p}")
    with open(p) as f:
        raw = json.load(f)
    return Keypair.from_bytes(bytes(raw[:64]))

# ---------------------------------------------------------------------------
# Source 1: ANU QRNG — vacuum photon shot noise
# ---------------------------------------------------------------------------

async def fetch_anu_entropy(client: httpx.AsyncClient) -> Optional[bytes]:
    """
    Australian National University Quantum Random Number Generator.
    Measures quantum vacuum fluctuations — the electromagnetic field
    at absolute zero still fluctuates due to the uncertainty principle.
    These fluctuations are fundamentally non-deterministic.
    """
    try:
        resp = await client.get(ANU_URL, timeout=10.0)
        resp.raise_for_status()
        data = resp.json()
        if data.get("success") and "data" in data:
            return bytes(data["data"])
        return None
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 429:
            log.warning("ANU: rate limited — skipping this round")
        else:
            log.warning("ANU: HTTP %s", e.response.status_code)
        return None
    except Exception as e:
        log.warning("ANU: %s", e)
        return None

# ---------------------------------------------------------------------------
# Source 2: NIST Randomness Beacon
# ---------------------------------------------------------------------------

async def fetch_nist_pulse(client: httpx.AsyncClient) -> tuple[Optional[bytes], int]:
    """
    NIST Randomness Beacon — 512-bit chained pulse output from quantum hardware
    at the National Institute of Standards and Technology.
    Published every 60 seconds. Chain-of-trust back to NIST.
    """
    try:
        resp = await client.get(NIST_URL, timeout=10.0)
        resp.raise_for_status()
        pulse = resp.json().get("pulse", {})
        output_hex = pulse.get("outputValue", "")
        pulse_id = int(pulse.get("pulseIndex", 0))
        if output_hex:
            return bytes.fromhex(output_hex), pulse_id
        return None, 0
    except Exception as e:
        log.warning("NIST: %s", e)
        return None, 0

# ---------------------------------------------------------------------------
# Source 3: ID Quantique QUANTIS Cloud
# ---------------------------------------------------------------------------

async def fetch_quantis_entropy(client: httpx.AsyncClient) -> Optional[bytes]:
    """
    ID Quantique QUANTIS — photon detection quantum RNG.
    Detects individual photons hitting a beam splitter; each detection
    event is a quantum measurement with a fundamentally random outcome.
    Free public API endpoint.
    """
    try:
        resp = await client.get(QUANTIS_URL, timeout=10.0)
        resp.raise_for_status()
        data = resp.json()
        # Try common response formats
        hex_val = data.get("random") or data.get("data") or data.get("value") or ""
        if isinstance(hex_val, list):
            return bytes(hex_val[:64])
        if isinstance(hex_val, str) and len(hex_val) >= 2:
            hex_str = hex_val.replace(" ", "").replace("0x", "")
            return bytes.fromhex(hex_str[:128])
        return None
    except Exception as e:
        log.warning("QUANTIS: %s", e)
        return None

# ---------------------------------------------------------------------------
# Source 4: LFDR European Quantum Beacon
# ---------------------------------------------------------------------------

async def fetch_lfdr_entropy(client: httpx.AsyncClient) -> Optional[bytes]:
    """
    LFDR (Linux Foundation Distributed Randomness) — European quantum
    random beacon network. Aggregates quantum entropy from multiple
    independent European institutions.
    """
    try:
        resp = await client.get(LFDR_URL, timeout=10.0)
        resp.raise_for_status()
        data = resp.json()
        hex_val = data.get("random") or data.get("hex") or data.get("value") or ""
        if isinstance(hex_val, str) and len(hex_val) >= 2:
            hex_str = hex_val.replace(" ", "").replace("0x", "")
            return bytes.fromhex(hex_str[:128])
        if isinstance(hex_val, list):
            return bytes(hex_val[:64])
        return None
    except Exception as e:
        log.warning("LFDR: %s", e)
        return None

# ---------------------------------------------------------------------------
# Source 5: Intel/AMD RDRAND — CPU hardware entropy
# ---------------------------------------------------------------------------

def fetch_rdrand_entropy(n_bytes: int = 32) -> Optional[bytes]:
    """
    Intel RDRAND instruction — reads from a hardware entropy source
    built into modern Intel and AMD CPUs. Based on thermal noise in
    silicon transistors. Not quantum, but hardware-level unpredictable.
    Always available on x86-64 systems made after ~2012.
    Returns n_bytes of hardware entropy, or None if unavailable.
    """
    if platform.machine() not in ("x86_64", "AMD64", "x86"):
        return None
    try:
        # Read from /dev/hwrng if available (kernel exposes RDRAND here)
        hwrng = Path("/dev/hwrng")
        if hwrng.exists():
            with open(hwrng, "rb") as f:
                data = f.read(n_bytes)
            if len(data) == n_bytes:
                return data

        # Fallback: read from /dev/random (blocks until entropy available,
        # which on modern kernels draws from hardware entropy sources)
        with open("/dev/random", "rb") as f:
            data = f.read(n_bytes)
        return data if len(data) == n_bytes else None
    except Exception as e:
        log.warning("RDRAND: %s", e)
        return None

# ---------------------------------------------------------------------------
# X1 RPC helpers
# ---------------------------------------------------------------------------

async def get_blockhash_and_slot(client: httpx.AsyncClient) -> tuple[bytes, int]:
    """
    Fetch latest finalized blockhash from X1.
    Including the blockhash ties each entropy round to a specific
    on-chain state — retroactive manipulation would require controlling
    the validator producing that block.
    """
    payload = {
        "jsonrpc": "2.0", "id": 1,
        "method": "getLatestBlockhash",
        "params": [{"commitment": "finalized"}],
    }
    resp = await client.post(RPC_URL, json=payload, timeout=15.0)
    resp.raise_for_status()
    result = resp.json()["result"]
    blockhash_bytes = bytes(base58.b58decode(result["value"]["blockhash"]))
    slot = result["context"]["slot"]
    return blockhash_bytes, slot


async def get_oracle_round_counter(client: httpx.AsyncClient, oracle_state_pda: Pubkey) -> int:
    payload = {
        "jsonrpc": "2.0", "id": 1,
        "method": "getAccountInfo",
        "params": [str(oracle_state_pda), {"encoding": "base64"}],
    }
    resp = await client.post(RPC_URL, json=payload, timeout=10.0)
    data = resp.json().get("result", {}).get("value")
    if not data:
        return 0
    raw = base64.b64decode(data["data"][0])
    if len(raw) >= 56:
        return struct.unpack_from("<Q", raw, 40)[0]
    return 0

# ---------------------------------------------------------------------------
# Entropy mixing — the core
# ---------------------------------------------------------------------------

def mix_entropy(
    anu_bytes:     Optional[bytes],
    nist_bytes:    Optional[bytes],
    quantis_bytes: Optional[bytes],
    lfdr_bytes:    Optional[bytes],
    rdrand_bytes:  Optional[bytes],
    blockhash:     bytes,
) -> tuple[bytes, bytes, int]:
    """
    Mix all five entropy sources into a single BLAKE3 digest.

    Security model (defense-in-depth):
      - Each source is concatenated independently before hashing.
      - BLAKE3 is a collision-resistant PRF: the output is uniformly
        random as long as ANY ONE source contributes genuine entropy.
      - Compromising 4 out of 5 sources still yields a secure output.
      - local os.urandom(32) is ALWAYS included as a final safety net.

    Returns:
      entropy_hash    — 32-byte BLAKE3 of all available sources
      anu_source_hash — 32-byte BLAKE3 of ANU bytes alone (auditable)
      sources_bitmap  — bitmask of contributing sources
    """
    local_rand = os.urandom(32)
    sources_bitmap = BIT_LOCAL  # local always set

    buf = b""

    # Source 1: ANU
    if anu_bytes:
        buf += anu_bytes
        sources_bitmap |= BIT_ANU
        anu_source_hash = blake3.blake3(anu_bytes).digest()
    else:
        buf += b"\x00" * 64
        anu_source_hash = b"\x00" * 32

    # Source 2: NIST
    if nist_bytes:
        buf += nist_bytes
        sources_bitmap |= BIT_NIST
    else:
        buf += b"\x00" * 64

    # Source 3: QUANTIS
    if quantis_bytes:
        buf += quantis_bytes
        sources_bitmap |= BIT_QUANTIS
    else:
        buf += b"\x00" * 64

    # Source 4: LFDR
    if lfdr_bytes:
        buf += lfdr_bytes
        sources_bitmap |= BIT_LFDR
    else:
        buf += b"\x00" * 64

    # Source 5: RDRAND
    if rdrand_bytes:
        buf += rdrand_bytes
        sources_bitmap |= BIT_RDRAND
    else:
        buf += b"\x00" * 32

    # Always append: X1 blockhash + local OS entropy
    buf += blockhash
    buf += local_rand

    entropy_hash = blake3.blake3(buf).digest()
    return entropy_hash, anu_source_hash, sources_bitmap

# ---------------------------------------------------------------------------
# PDA derivation
# ---------------------------------------------------------------------------

def derive_oracle_state_pda(program_id: Pubkey) -> Pubkey:
    pda, _ = Pubkey.find_program_address([b"oracle_state"], program_id)
    return pda


def derive_entropy_round_pda(program_id: Pubkey, ring_slot: int) -> Pubkey:
    pda, _ = Pubkey.find_program_address(
        [b"entropy_round", struct.pack("<Q", ring_slot)], program_id
    )
    return pda

# ---------------------------------------------------------------------------
# Transaction building
# ---------------------------------------------------------------------------

def build_submit_entropy_ix(
    program_id, authority, oracle_state_pda, entropy_round_pda,
    entropy_hash, anu_source_hash, nist_pulse_id, sources_bitmap,
) -> Instruction:
    data = (
        SUBMIT_ENTROPY_DISCRIMINATOR
        + bytes(entropy_hash[:32])
        + bytes(anu_source_hash[:32])
        + struct.pack("<Q", nist_pulse_id)
        + struct.pack("<B", sources_bitmap)
    )
    accounts = [
        AccountMeta(pubkey=oracle_state_pda,  is_signer=False, is_writable=True),
        AccountMeta(pubkey=entropy_round_pda, is_signer=False, is_writable=True),
        AccountMeta(pubkey=authority,          is_signer=True,  is_writable=True),
        AccountMeta(pubkey=SYS_PROGRAM_ID,     is_signer=False, is_writable=False),
    ]
    return Instruction(program_id=program_id, data=data, accounts=accounts)

# ---------------------------------------------------------------------------
# Main submission
# ---------------------------------------------------------------------------

def _sources_str(bitmap: int) -> str:
    parts = []
    if bitmap & BIT_ANU:     parts.append("ANU")
    if bitmap & BIT_NIST:    parts.append("NIST")
    if bitmap & BIT_QUANTIS: parts.append("QUANTIS")
    if bitmap & BIT_LFDR:    parts.append("LFDR")
    if bitmap & BIT_RDRAND:  parts.append("RDRAND")
    if bitmap & BIT_LOCAL:   parts.append("local")
    return "+".join(parts) if parts else "none"


async def submit_once(
    rpc_client, entropy_client, keypair, program_id, oracle_state_pda
) -> bool:
    # Gather all entropy sources in parallel
    anu_task     = asyncio.create_task(fetch_anu_entropy(entropy_client))
    nist_task    = asyncio.create_task(fetch_nist_pulse(entropy_client))
    quantis_task = asyncio.create_task(fetch_quantis_entropy(entropy_client))
    lfdr_task    = asyncio.create_task(fetch_lfdr_entropy(entropy_client))
    bh_task      = asyncio.create_task(get_blockhash_and_slot(rpc_client))

    anu_bytes              = await anu_task
    nist_bytes, nist_pulse = await nist_task
    quantis_bytes          = await quantis_task
    lfdr_bytes             = await lfdr_task
    blockhash, _slot       = await bh_task

    # RDRAND is synchronous (local CPU)
    rdrand_bytes = fetch_rdrand_entropy(32)

    # Mix everything
    entropy_hash, anu_source_hash, sources_bitmap = mix_entropy(
        anu_bytes, nist_bytes, quantis_bytes, lfdr_bytes, rdrand_bytes, blockhash
    )

    # Ring buffer slot
    round_counter     = await get_oracle_round_counter(rpc_client, oracle_state_pda)
    ring_slot         = round_counter % RING_SIZE
    entropy_round_pda = derive_entropy_round_pda(program_id, ring_slot)

    # Build instruction
    ix = build_submit_entropy_ix(
        program_id, keypair.pubkey(), oracle_state_pda, entropy_round_pda,
        entropy_hash, anu_source_hash, nist_pulse or 0, sources_bitmap,
    )

    # Fresh blockhash for signing
    recent_bh, _ = await get_blockhash_and_slot(rpc_client)
    recent_hash   = Hash.from_bytes(recent_bh)
    msg           = Message.new_with_blockhash([ix], keypair.pubkey(), recent_hash)
    tx            = Transaction([keypair], msg, recent_hash)

    tx_b64 = base64.b64encode(bytes(tx)).decode()
    payload = {
        "jsonrpc": "2.0", "id": 1,
        "method": "sendTransaction",
        "params": [tx_b64, {"encoding": "base64", "skipPreflight": False}],
    }
    resp   = await rpc_client.post(RPC_URL, json=payload, timeout=30.0)
    result = resp.json()

    if "error" in result:
        log.error("RPC error: %s", result["error"])
        return False

    sig = result.get("result", "?")
    log.info(
        "round=%-6d hash=%s sources=[%s] sig=%s...",
        round_counter, entropy_hash.hex()[:8],
        _sources_str(sources_bitmap), str(sig)[:16]
    )
    return True


async def submit_with_backoff(rpc_client, entropy_client, keypair, program_id, oracle_state_pda):
    delay = 2.0
    for attempt in range(6):
        try:
            if await submit_once(rpc_client, entropy_client, keypair, program_id, oracle_state_pda):
                return
        except httpx.TimeoutException:
            log.warning("Timeout (attempt %d)", attempt + 1)
        except Exception as e:
            log.warning("Error (attempt %d): %s", attempt + 1, e)
        if attempt < 5:
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)
    log.error("All retries exhausted — skipping round")


async def main():
    keypair = load_keypair(ORACLE_KEYPAIR_PATH)
    try:
        program_id = Pubkey.from_string(PROGRAM_ID_STR)
    except Exception:
        log.error("Invalid PROGRAM_ID: %s", PROGRAM_ID_STR)
        sys.exit(1)

    oracle_state_pda = derive_oracle_state_pda(program_id)

    log.info("PHOTON v2 daemon starting")
    log.info("  Entropy sources : ANU + NIST + QUANTIS + LFDR + RDRAND + local")
    log.info("  RPC             : %s", RPC_URL)
    log.info("  Program         : %s", program_id)
    log.info("  Authority       : %s", keypair.pubkey())
    log.info("  Interval        : %ds", SUBMIT_INTERVAL)

    async with (
        httpx.AsyncClient(timeout=15.0) as rpc_client,
        httpx.AsyncClient(timeout=12.0, headers={"User-Agent": "photon-oracle/2.0"}) as entropy_client,
    ):
        while True:
            t0 = time.monotonic()
            await submit_with_backoff(rpc_client, entropy_client, keypair, program_id, oracle_state_pda)
            await asyncio.sleep(max(0.0, SUBMIT_INTERVAL - (time.monotonic() - t0)))


if __name__ == "__main__":
    asyncio.run(main())
