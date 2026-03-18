#!/usr/bin/env python3
"""
PHOTON CLI — Query the Quantum Entropy Oracle on-chain
Inventor & Commissioner: Masked Gaming (@MaskedandDegen) | EFCfT1VrW9dHHQKauc3XUmjdDYBMcoEwQELVFS5uxNAB
Builder: Theo (@xxen_bot)

Usage:
  python photon_cli.py latest            — show latest entropy round
  python photon_cli.py history <n>       — show last N rounds
  python photon_cli.py request <seed>    — submit a random request (costs 0.001 SOL)
"""

import asyncio
import os
import sys
import json
import struct
import base64
import argparse
import datetime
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

load_dotenv()

RPC_URL        = os.getenv("RPC_URL", "https://rpc.mainnet.x1.xyz")
PROGRAM_ID_STR = os.getenv("PROGRAM_ID", "PHOTxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx")
KEYPAIR_PATH   = os.getenv("ORACLE_KEYPAIR_PATH", "~/.config/solana/id.json")

# Anchor discriminator for request_random: sha256("global:request_random")[:8]
REQUEST_RANDOM_DISCRIMINATOR = b'\x35\x7a\x1b\xcc\x21\x3b\x44\x9f'  # placeholder

BIT_ANU   = 0x01
BIT_NIST  = 0x02
BIT_LOCAL = 0x04

RING_SIZE = 256


# ---------------------------------------------------------------------------
# RPC helpers
# ---------------------------------------------------------------------------

async def rpc_post(client: httpx.AsyncClient, payload: dict) -> dict:
    resp = await client.post(RPC_URL, json=payload, timeout=15.0)
    resp.raise_for_status()
    return resp.json()


async def get_account_data(client: httpx.AsyncClient, pubkey: Pubkey) -> Optional[bytes]:
    result = await rpc_post(client, {
        "jsonrpc": "2.0", "id": 1,
        "method": "getAccountInfo",
        "params": [str(pubkey), {"encoding": "base64"}],
    })
    val = result.get("result", {}).get("value")
    if not val:
        return None
    return base64.b64decode(val["data"][0])


async def get_latest_blockhash(client: httpx.AsyncClient) -> tuple[bytes, int]:
    result = await rpc_post(client, {
        "jsonrpc": "2.0", "id": 1,
        "method": "getLatestBlockhash",
        "params": [{"commitment": "finalized"}],
    })
    bh_b58 = result["result"]["value"]["blockhash"]
    slot   = result["result"]["context"]["slot"]
    return bytes(base58.b58decode(bh_b58)), slot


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
# Account parsing
# ---------------------------------------------------------------------------

def parse_oracle_state(data: bytes) -> dict:
    """
    OracleState layout (after 8-byte discriminator):
      [8:40]  authority  (Pubkey, 32 bytes)
      [40:48] round_counter (u64 le)
      [48:56] latest_round_id (u64 le)
      [56]    bump (u8)
    """
    if len(data) < 57:
        raise ValueError(f"OracleState too short: {len(data)} bytes")
    authority      = Pubkey.from_bytes(data[8:40])
    round_counter  = struct.unpack_from("<Q", data, 40)[0]
    latest_round   = struct.unpack_from("<Q", data, 48)[0]
    bump           = data[56]
    return {
        "authority":      str(authority),
        "round_counter":  round_counter,
        "latest_round_id": latest_round,
        "bump":           bump,
    }


def parse_entropy_round(data: bytes) -> dict:
    """
    EntropyRound layout (after 8-byte discriminator):
      [8:16]   round_id (u64 le)
      [16:48]  entropy_hash [u8;32]
      [48:80]  anu_source_hash [u8;32]
      [80:88]  nist_pulse_id (u64 le)
      [88:96]  slot (u64 le)
      [96:104] timestamp (i64 le)
      [104]    sources_bitmap (u8)
      [105]    bump (u8)
    """
    if len(data) < 106:
        raise ValueError(f"EntropyRound too short: {len(data)} bytes")
    round_id        = struct.unpack_from("<Q", data, 8)[0]
    entropy_hash    = data[16:48].hex()
    anu_source_hash = data[48:80].hex()
    nist_pulse_id   = struct.unpack_from("<Q", data, 80)[0]
    slot            = struct.unpack_from("<Q", data, 88)[0]
    timestamp       = struct.unpack_from("<q", data, 96)[0]
    sources_bitmap  = data[104]
    return {
        "round_id":       round_id,
        "entropy_hash":   entropy_hash,
        "anu_source_hash": anu_source_hash,
        "nist_pulse_id":  nist_pulse_id,
        "slot":           slot,
        "timestamp":      timestamp,
        "sources_bitmap": sources_bitmap,
    }


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

def sources_label(bitmap: int) -> str:
    parts = []
    if bitmap & BIT_ANU:   parts.append("ANU")
    if bitmap & BIT_NIST:  parts.append("NIST")
    if bitmap & BIT_LOCAL: parts.append("local")
    return " | ".join(parts) if parts else "none"


def format_round(r: dict) -> str:
    ts = datetime.datetime.utcfromtimestamp(r["timestamp"]).strftime("%Y-%m-%d %H:%M:%S UTC")
    sources = sources_label(r["sources_bitmap"])
    return (
        f"  Round      : {r['round_id']}\n"
        f"  Entropy    : {r['entropy_hash']}\n"
        f"  ANU Hash   : {r['anu_source_hash']}\n"
        f"  NIST Pulse : {r['nist_pulse_id']}\n"
        f"  Sources    : {sources} (0b{r['sources_bitmap']:08b})\n"
        f"  Slot       : {r['slot']}\n"
        f"  Timestamp  : {ts}"
    )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

async def cmd_latest(program_id: Pubkey) -> None:
    async with httpx.AsyncClient(timeout=15.0) as client:
        state_pda  = derive_oracle_state_pda(program_id)
        state_data = await get_account_data(client, state_pda)
        if state_data is None:
            print(f"ERROR: OracleState account not found at {state_pda}")
            print("Has the oracle been initialized? Check PROGRAM_ID in .env")
            return

        state = parse_oracle_state(state_data)
        latest_id  = state["latest_round_id"]
        ring_slot  = latest_id % RING_SIZE
        round_pda  = derive_entropy_round_pda(program_id, ring_slot)
        round_data = await get_account_data(client, round_pda)

        if round_data is None:
            print(f"ERROR: EntropyRound PDA not found at {round_pda}")
            return

        rnd = parse_entropy_round(round_data)
        print(f"PHOTON Oracle — Latest Round")
        print(f"  OracleState : {state_pda}")
        print(f"  Total Rounds: {state['round_counter']}")
        print(format_round(rnd))


async def cmd_history(program_id: Pubkey, n: int) -> None:
    async with httpx.AsyncClient(timeout=15.0) as client:
        state_pda  = derive_oracle_state_pda(program_id)
        state_data = await get_account_data(client, state_pda)
        if state_data is None:
            print(f"ERROR: OracleState account not found. Check PROGRAM_ID.")
            return

        state = parse_oracle_state(state_data)
        latest_id = state["latest_round_id"]
        count = min(n, state["round_counter"], RING_SIZE)

        print(f"PHOTON Oracle — Last {count} rounds (latest: {latest_id})")
        print("-" * 60)

        for i in range(count):
            target_id = latest_id - i
            if target_id < 0:
                break
            ring_slot = target_id % RING_SIZE
            round_pda = derive_entropy_round_pda(program_id, ring_slot)
            round_data = await get_account_data(client, round_pda)
            if round_data is None:
                print(f"  Round {target_id}: [not found]")
                continue
            rnd = parse_entropy_round(round_data)
            # Skip stale ring slots (overwritten by newer rounds)
            if rnd["round_id"] != target_id:
                print(f"  Round {target_id}: [overwritten by round {rnd['round_id']}]")
                continue
            print(format_round(rnd))
            print("-" * 60)


async def cmd_request(program_id: Pubkey, seed_str: str) -> None:
    """
    Submit a request_random instruction.
    Costs 0.001 SOL. Prints the deterministic result.
    """
    from pathlib import Path
    keypair_path = Path(KEYPAIR_PATH).expanduser()
    if not keypair_path.exists():
        print(f"ERROR: keypair not found at {keypair_path}")
        return

    with open(keypair_path) as f:
        raw = json.load(f)
    keypair = Keypair.from_bytes(bytes(raw[:64]))

    seed_bytes = seed_str.encode("utf-8")
    if len(seed_bytes) > 64:
        print("ERROR: seed must be ≤ 64 bytes")
        return

    async with httpx.AsyncClient(timeout=20.0) as client:
        state_pda  = derive_oracle_state_pda(program_id)
        state_data = await get_account_data(client, state_pda)
        if state_data is None:
            print("ERROR: OracleState not found.")
            return

        state      = parse_oracle_state(state_data)
        latest_id  = state["latest_round_id"]
        ring_slot  = latest_id % RING_SIZE
        round_pda  = derive_entropy_round_pda(program_id, ring_slot)

        # Build request_random instruction
        # Data layout: [discriminator 8] + [seed_len u32 le 4] + [seed_bytes n]
        data = (
            REQUEST_RANDOM_DISCRIMINATOR
            + struct.pack("<I", len(seed_bytes))
            + seed_bytes
        )
        accounts = [
            AccountMeta(pubkey=state_pda,          is_signer=False, is_writable=False),
            AccountMeta(pubkey=round_pda,           is_signer=False, is_writable=False),
            AccountMeta(pubkey=keypair.pubkey(),    is_signer=True,  is_writable=True),
            AccountMeta(pubkey=Pubkey.from_string(state["authority"]),
                        is_signer=False, is_writable=True),
            AccountMeta(pubkey=SYS_PROGRAM_ID,      is_signer=False, is_writable=False),
        ]
        ix = Instruction(program_id=program_id, data=data, accounts=accounts)

        recent_bh, _ = await get_latest_blockhash(client)
        recent_hash  = Hash.from_bytes(recent_bh)
        msg_obj      = Message.new_with_blockhash([ix], keypair.pubkey(), recent_hash)
        tx           = Transaction([keypair], msg_obj, recent_hash)

        tx_b64 = base64.b64encode(bytes(tx)).decode()
        result = await rpc_post(client, {
            "jsonrpc": "2.0", "id": 1,
            "method": "sendTransaction",
            "params": [tx_b64, {"encoding": "base64"}],
        })

        if "error" in result:
            print(f"ERROR: {result['error']}")
            return

        sig = result.get("result", "?")

        # Compute the expected result locally (deterministic)
        round_data = await get_account_data(client, round_pda)
        if round_data:
            rnd = parse_entropy_round(round_data)
            ent_hash = bytes.fromhex(rnd["entropy_hash"])
            import hashlib
            buf = seed_bytes + ent_hash + struct.pack("<Q", latest_id)
            local_result = hashlib.sha256(buf).hexdigest()
        else:
            local_result = "(could not compute locally)"

        print(f"PHOTON Random Request")
        print(f"  Seed       : {seed_str!r}")
        print(f"  Round      : {latest_id}")
        print(f"  Result     : {local_result}")
        print(f"  Sig        : {sig}")
        print(f"  Fee        : 0.001 SOL")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="PHOTON Oracle CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("latest", help="Show latest entropy round")

    hist = sub.add_parser("history", help="Show last N rounds")
    hist.add_argument("n", type=int, help="Number of rounds to show")

    req = sub.add_parser("request", help="Submit random request (costs 0.001 SOL)")
    req.add_argument("seed", type=str, help="Seed string (≤ 64 bytes)")

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)

    try:
        program_id = Pubkey.from_string(PROGRAM_ID_STR)
    except Exception:
        print(f"ERROR: Invalid PROGRAM_ID: {PROGRAM_ID_STR}")
        sys.exit(1)

    if args.command == "latest":
        asyncio.run(cmd_latest(program_id))
    elif args.command == "history":
        asyncio.run(cmd_history(program_id, args.n))
    elif args.command == "request":
        asyncio.run(cmd_request(program_id, args.seed))


if __name__ == "__main__":
    main()
