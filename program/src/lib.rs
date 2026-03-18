//! PHOTON — Quantum Entropy Oracle
//! Inventor & Commissioner: Masked Gaming (@MaskedandDegen) | EFCfT1VrW9dHHQKauc3XUmjdDYBMcoEwQELVFS5uxNAB
//! Builder: Theo (@xxen_bot)
//! Built: 2026-03-17
//! Network: X1 Mainnet
//!
//! This program stores verifiable quantum-entropy rounds on-chain.
//! Each round is keyed by (round_id % 256) as a PDA slot index,
//! implementing a 256-slot ring buffer of EntropyRound accounts.
//!
//! Entropy mixing (off-chain, see daemon):
//!   final_hash = BLAKE3(anu_bytes || nist_pulse_value || blockhash || os_random_32)
//!
//! Sources bitmap:
//!   bit 0 = ANU QRNG  (vacuum photon shot noise)
//!   bit 1 = NIST Randomness Beacon
//!   bit 2 = Local OS entropy

use anchor_lang::prelude::*;
use anchor_lang::system_program;

declare_id!("PHOTxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx");

/// Cost in lamports for request_random (0.001 SOL)
pub const REQUEST_FEE_LAMPORTS: u64 = 1_000_000;

/// Ring buffer size — we keep the last 256 rounds as separate PDAs
pub const RING_SIZE: u64 = 256;

#[program]
pub mod photon_oracle {
    use super::*;

    /// Initialize the oracle state account.
    /// Called once by the deployer; sets authority and zeroes the round counter.
    pub fn initialize(ctx: Context<Initialize>) -> Result<()> {
        let state = &mut ctx.accounts.oracle_state;
        state.authority = ctx.accounts.authority.key();
        state.round_counter = 0;
        state.bump = ctx.bumps.oracle_state;
        msg!("PHOTON oracle initialized. Authority: {}", state.authority);
        Ok(())
    }

    /// Submit a new entropy round.
    /// Only callable by the authority (oracle daemon keypair).
    ///
    /// Arguments:
    ///   entropy_hash    — BLAKE3(anu || nist || blockhash || os_random), 32 bytes
    ///   anu_source_hash — BLAKE3(raw ANU bytes) for independent auditability, 32 bytes
    ///   nist_pulse_id   — NIST beacon pulse ID for this round
    ///   sources_bitmap  — which sources contributed (bit 0=ANU, bit 1=NIST, bit 2=local)
    pub fn submit_entropy(
        ctx: Context<SubmitEntropy>,
        entropy_hash: [u8; 32],
        anu_source_hash: [u8; 32],
        nist_pulse_id: u64,
        sources_bitmap: u8,
    ) -> Result<()> {
        let state = &mut ctx.accounts.oracle_state;
        let round_account = &mut ctx.accounts.entropy_round;
        let clock = Clock::get()?;

        // Increment the global round counter
        let round_id = state.round_counter;
        state.round_counter = state.round_counter.checked_add(1).ok_or(PhotonError::Overflow)?;
        state.latest_round_id = round_id;

        // Populate the ring-buffer slot for this round
        round_account.round_id = round_id;
        round_account.entropy_hash = entropy_hash;
        round_account.anu_source_hash = anu_source_hash;
        round_account.nist_pulse_id = nist_pulse_id;
        round_account.slot = clock.slot;
        round_account.timestamp = clock.unix_timestamp;
        round_account.sources_bitmap = sources_bitmap;
        round_account.bump = ctx.bumps.entropy_round;

        // Emit a structured event for indexers / clients listening to program logs
        emit!(EntropySubmitted {
            round_id,
            entropy_hash,
            anu_source_hash,
            nist_pulse_id,
            slot: clock.slot,
            timestamp: clock.unix_timestamp,
            sources_bitmap,
        });

        // Log a short summary (daemon matches this format for its one-liner)
        msg!(
            "PHOTON round={} hash={} sources={:#010b} slot={}",
            round_id,
            hex_prefix_8(&entropy_hash),
            sources_bitmap,
            clock.slot
        );

        Ok(())
    }

    /// Request a deterministic random value derived from a caller-supplied seed
    /// and the current latest entropy round.
    ///
    /// The result is: SHA256(seed_bytes || latest_entropy_hash || round_id_le_bytes)
    /// This is deterministic and verifiable by anyone with the inputs.
    ///
    /// Costs 0.001 SOL; fee goes to oracle authority.
    pub fn request_random(ctx: Context<RequestRandom>, seed: Vec<u8>) -> Result<[u8; 32]> {
        require!(seed.len() <= 64, PhotonError::SeedTooLong);

        let state = &ctx.accounts.oracle_state;
        let round_account = &ctx.accounts.entropy_round;
        let clock = Clock::get()?;

        // Verify the round account corresponds to the latest round
        require!(
            round_account.round_id == state.latest_round_id,
            PhotonError::StaleRound
        );

        // Transfer fee from caller to authority using system program CPI
        let cpi_ctx = CpiContext::new(
            ctx.accounts.system_program.to_account_info(),
            system_program::Transfer {
                from: ctx.accounts.caller.to_account_info(),
                to: ctx.accounts.authority.to_account_info(),
            },
        );
        system_program::transfer(cpi_ctx, REQUEST_FEE_LAMPORTS)?;

        // Derive the output: SHA-256(seed || entropy_hash || round_id_le64)
        // We use the on-chain hash_instruction via solana's syscall
        let mut input = Vec::with_capacity(seed.len() + 32 + 8);
        input.extend_from_slice(&seed);
        input.extend_from_slice(&round_account.entropy_hash);
        input.extend_from_slice(&round_account.round_id.to_le_bytes());

        let result = anchor_lang::solana_program::hash::hash(&input);
        let result_bytes: [u8; 32] = result.to_bytes();

        emit!(RandomRequested {
            caller: ctx.accounts.caller.key(),
            seed_hash: anchor_lang::solana_program::hash::hash(&seed).to_bytes(),
            result: result_bytes,
            round_id: round_account.round_id,
            slot: clock.slot,
        });

        msg!(
            "PHOTON random result={} for caller={} round={}",
            hex_prefix_8(&result_bytes),
            ctx.accounts.caller.key(),
            round_account.round_id
        );

        Ok(result_bytes)
    }
}

// ---------------------------------------------------------------------------
// Account structures
// ---------------------------------------------------------------------------

/// Global oracle state — one per program deployment
#[account]
#[derive(Default)]
pub struct OracleState {
    /// The keypair that is allowed to call submit_entropy
    pub authority: Pubkey,
    /// Monotonically increasing round counter (next round_id to assign)
    pub round_counter: u64,
    /// The round_id of the most recently submitted round
    pub latest_round_id: u64,
    /// PDA bump seed
    pub bump: u8,
}

impl OracleState {
    pub const LEN: usize = 8  // anchor discriminator
        + 32   // authority
        + 8    // round_counter
        + 8    // latest_round_id
        + 1;   // bump
}

/// One entropy round — stored as a PDA keyed by (round_id % RING_SIZE)
/// Older rounds are overwritten as the ring advances past 256.
#[account]
#[derive(Default)]
pub struct EntropyRound {
    /// The round ID that last wrote this slot
    pub round_id: u64,
    /// BLAKE3(anu_bytes || nist_pulse_value || blockhash || os_random_32)
    pub entropy_hash: [u8; 32],
    /// BLAKE3(raw ANU bytes) — lets anyone verify the ANU contribution independently
    pub anu_source_hash: [u8; 32],
    /// NIST beacon pulse ID (chain of trust back to NIST)
    pub nist_pulse_id: u64,
    /// Solana slot at submission time
    pub slot: u64,
    /// Unix timestamp at submission time
    pub timestamp: i64,
    /// Bitmask: bit0=ANU, bit1=NIST, bit2=local OS entropy
    pub sources_bitmap: u8,
    /// PDA bump seed
    pub bump: u8,
}

impl EntropyRound {
    pub const LEN: usize = 8  // anchor discriminator
        + 8    // round_id
        + 32   // entropy_hash
        + 32   // anu_source_hash
        + 8    // nist_pulse_id
        + 8    // slot
        + 8    // timestamp
        + 1    // sources_bitmap
        + 1;   // bump
}

// ---------------------------------------------------------------------------
// Instruction contexts
// ---------------------------------------------------------------------------

#[derive(Accounts)]
pub struct Initialize<'info> {
    #[account(
        init,
        payer = authority,
        space = OracleState::LEN,
        seeds = [b"oracle_state"],
        bump
    )]
    pub oracle_state: Account<'info, OracleState>,

    #[account(mut)]
    pub authority: Signer<'info>,

    pub system_program: Program<'info, System>,
}

#[derive(Accounts)]
pub struct SubmitEntropy<'info> {
    #[account(
        mut,
        seeds = [b"oracle_state"],
        bump = oracle_state.bump,
        has_one = authority
    )]
    pub oracle_state: Account<'info, OracleState>,

    /// The ring-buffer slot for this round: PDA seed includes the slot index
    /// so that round N goes to slot (N % 256), overwriting the oldest entry.
    #[account(
        init_if_needed,
        payer = authority,
        space = EntropyRound::LEN,
        seeds = [
            b"entropy_round",
            &(oracle_state.round_counter % RING_SIZE).to_le_bytes()
        ],
        bump
    )]
    pub entropy_round: Account<'info, EntropyRound>,

    #[account(mut)]
    pub authority: Signer<'info>,

    pub system_program: Program<'info, System>,
}

#[derive(Accounts)]
pub struct RequestRandom<'info> {
    #[account(
        seeds = [b"oracle_state"],
        bump = oracle_state.bump,
    )]
    pub oracle_state: Account<'info, OracleState>,

    /// The latest entropy round — caller must pass the correct PDA
    #[account(
        seeds = [
            b"entropy_round",
            &(oracle_state.latest_round_id % RING_SIZE).to_le_bytes()
        ],
        bump = entropy_round.bump
    )]
    pub entropy_round: Account<'info, EntropyRound>,

    #[account(mut)]
    pub caller: Signer<'info>,

    /// CHECK: authority receives the fee; validated via oracle_state.authority
    #[account(
        mut,
        address = oracle_state.authority
    )]
    pub authority: UncheckedAccount<'info>,

    pub system_program: Program<'info, System>,
}

// ---------------------------------------------------------------------------
// Events
// ---------------------------------------------------------------------------

#[event]
pub struct EntropySubmitted {
    pub round_id: u64,
    pub entropy_hash: [u8; 32],
    pub anu_source_hash: [u8; 32],
    pub nist_pulse_id: u64,
    pub slot: u64,
    pub timestamp: i64,
    pub sources_bitmap: u8,
}

#[event]
pub struct RandomRequested {
    pub caller: Pubkey,
    pub seed_hash: [u8; 32],
    pub result: [u8; 32],
    pub round_id: u64,
    pub slot: u64,
}

// ---------------------------------------------------------------------------
// Errors
// ---------------------------------------------------------------------------

#[error_code]
pub enum PhotonError {
    #[msg("Round counter overflow")]
    Overflow,
    #[msg("Seed must be 64 bytes or fewer")]
    SeedTooLong,
    #[msg("Entropy round is stale; re-fetch oracle_state to get latest_round_id")]
    StaleRound,
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/// Returns the first 8 hex characters of a 32-byte hash for compact logging
fn hex_prefix_8(bytes: &[u8; 32]) -> String {
    bytes[..4]
        .iter()
        .map(|b| format!("{:02x}", b))
        .collect()
}
