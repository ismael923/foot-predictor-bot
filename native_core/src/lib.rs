//! Noyau natif Rust haute performance pour ORYX Sport (Terminat-AI) & ORYX Assistance.
//! Expose une ABI C sécurisée (`oryx_rust_engine.dll` / `.so` / `.dylib`) sans dépendance externe.

use std::slice;

#[inline]
fn xorshift64(state: &mut u64) -> f64 {
    let mut x = *state;
    x ^= x >> 12;
    x ^= x << 25;
    x ^= x >> 27;
    *state = x;
    let v = x.wrapping_mul(0x2545_F491_4F6C_DD1D);
    // Retourne un flottant uniforme strictement dans (0.0, 1.0)
    ((v >> 11) as f64 + 0.5) / ((1u64 << 53) as f64)
}

#[inline]
fn sample_poisson(lam: f64, rng_state: &mut u64) -> u32 {
    let target = (-lam).exp();
    let mut k: u32 = 0;
    let mut p = 1.0_f64;
    loop {
        k += 1;
        p *= xorshift64(rng_state);
        if p <= target || k >= 64 {
            return k - 1;
        }
    }
}

/// Calcule la matrice de Poisson 1X2 + Over 2.5 + BTTS sur grille [0..8]x[0..8].
/// `out_probs` doit pointer vers un tableau de 5 `f64` : [p_home, p_draw, p_away, p_over25, p_btts].
#[no_mangle]
pub unsafe extern "C" fn oryx_poisson_1x2_btts(
    lam1: f64,
    lam2: f64,
    out_probs: *mut f64,
) -> i32 {
    if out_probs.is_null() || !lam1.is_finite() || !lam2.is_finite() {
        return -1;
    }
    let l1 = lam1.clamp(0.05, 10.0);
    let l2 = lam2.clamp(0.05, 10.0);

    let mut pmf1 = [0.0_f64; 9];
    let mut pmf2 = [0.0_f64; 9];
    let mut fact = 1.0_f64;
    let e1 = (-l1).exp();
    let e2 = (-l2).exp();
    for k in 0..9 {
        if k > 0 {
            fact *= k as f64;
        }
        pmf1[k] = e1 * l1.powi(k as i32) / fact;
        pmf2[k] = e2 * l2.powi(k as i32) / fact;
    }

    let mut p_home = 0.0_f64;
    let mut p_draw = 0.0_f64;
    let mut p_away = 0.0_f64;
    let mut p_over25 = 0.0_f64;
    let mut p_btts = 0.0_f64;

    for g1 in 0..9 {
        let p1 = pmf1[g1];
        for g2 in 0..9 {
            let p = p1 * pmf2[g2];
            if g1 > g2 {
                p_home += p;
            } else if g1 == g2 {
                p_draw += p;
            } else {
                p_away += p;
            }
            if g1 + g2 >= 3 {
                p_over25 += p;
            }
            if g1 > 0 && g2 > 0 {
                p_btts += p;
            }
        }
    }

    let total = (p_home + p_draw + p_away).max(1e-12);
    let out = slice::from_raw_parts_mut(out_probs, 5);
    out[0] = p_home / total;
    out[1] = p_draw / total;
    out[2] = p_away / total;
    out[3] = p_over25.clamp(0.0, 1.0);
    out[4] = p_btts.clamp(0.0, 1.0);
    0
}

/// Simulation Monte Carlo de `iterations` matchs selon Poisson(lam1, lam2).
/// `out_stats` doit pointer vers un tableau de 10 `f64` :
/// [p_home, p_draw, p_away, p_over25, p_btts, avg_g1, avg_g2, top_g1, top_g2, top_prob].
#[no_mangle]
pub unsafe extern "C" fn oryx_monte_carlo_match(
    lam1: f64,
    lam2: f64,
    iterations: u32,
    seed: u64,
    out_stats: *mut f64,
) -> i32 {
    if out_stats.is_null() || iterations == 0 || !lam1.is_finite() || !lam2.is_finite() {
        return -1;
    }
    let iters = iterations.min(1_000_000);
    let l1 = lam1.clamp(0.05, 10.0);
    let l2 = lam2.clamp(0.05, 10.0);
    let mut state = if seed == 0 { 0x9E37_79B9_7F4A_7C15 } else { seed };

    let mut wins1: u32 = 0;
    let mut draws: u32 = 0;
    let mut wins2: u32 = 0;
    let mut over25: u32 = 0;
    let mut btts: u32 = 0;
    let mut sum_g1: u64 = 0;
    let mut sum_g2: u64 = 0;
    let mut score_counts = [[0u32; 11]; 11];

    for _ in 0..iters {
        let g1 = sample_poisson(l1, &mut state);
        let g2 = sample_poisson(l2, &mut state);
        if g1 > g2 {
            wins1 += 1;
        } else if g1 == g2 {
            draws += 1;
        } else {
            wins2 += 1;
        }
        if g1 + g2 >= 3 {
            over25 += 1;
        }
        if g1 > 0 && g2 > 0 {
            btts += 1;
        }
        sum_g1 += g1 as u64;
        sum_g2 += g2 as u64;
        let idx1 = (g1 as usize).min(10);
        let idx2 = (g2 as usize).min(10);
        score_counts[idx1][idx2] += 1;
    }

    let mut top_g1: usize = 0;
    let mut top_g2: usize = 0;
    let mut top_count: u32 = 0;
    for i in 0..11 {
        for j in 0..11 {
            if score_counts[i][j] > top_count {
                top_count = score_counts[i][j];
                top_g1 = i;
                top_g2 = j;
            }
        }
    }

    let n_f = iters as f64;
    let out = slice::from_raw_parts_mut(out_stats, 10);
    out[0] = (wins1 as f64) / n_f;
    out[1] = (draws as f64) / n_f;
    out[2] = (wins2 as f64) / n_f;
    out[3] = (over25 as f64) / n_f;
    out[4] = (btts as f64) / n_f;
    out[5] = (sum_g1 as f64) / n_f;
    out[6] = (sum_g2 as f64) / n_f;
    out[7] = top_g1 as f64;
    out[8] = top_g2 as f64;
    out[9] = (top_count as f64) / n_f;
    0
}

/// Similarité cosinus entre deux vecteurs d'embeddings de longueur `n`.
#[no_mangle]
pub unsafe extern "C" fn oryx_cosine_similarity(
    a: *const f64,
    b: *const f64,
    n: usize,
) -> f64 {
    if a.is_null() || b.is_null() || n == 0 {
        return 0.0;
    }
    let va = slice::from_raw_parts(a, n);
    let vb = slice::from_raw_parts(b, n);
    let mut dot = 0.0_f64;
    let mut na = 0.0_f64;
    let mut nb = 0.0_f64;
    for i in 0..n {
        let x = va[i];
        let y = vb[i];
        dot += x * y;
        na += x * x;
        nb += y * y;
    }
    let denom = na.sqrt() * nb.sqrt();
    if denom <= 1e-15 || !denom.is_finite() {
        0.0
    } else {
        (dot / denom).clamp(-1.0, 1.0)
    }
}

/// Calcule Brier Score et Log-Loss sur `n` prédictions.
/// `out_metrics` doit pointer vers 2 `f64` : [brier_score, log_loss].
#[no_mangle]
pub unsafe extern "C" fn oryx_brier_logloss(
    probs: *const f64,
    outcomes: *const f64,
    n: usize,
    out_metrics: *mut f64,
) -> i32 {
    if probs.is_null() || outcomes.is_null() || out_metrics.is_null() || n == 0 {
        return -1;
    }
    let ps = slice::from_raw_parts(probs, n);
    let ys = slice::from_raw_parts(outcomes, n);
    let mut brier_sum = 0.0_f64;
    let mut ll_sum = 0.0_f64;
    for i in 0..n {
        let p = ps[i].clamp(1e-6, 1.0 - 1e-6);
        let y = ys[i].clamp(0.0, 1.0);
        let diff = p - y;
        brier_sum += diff * diff;
        ll_sum -= y * p.ln() + (1.0 - y) * (1.0 - p).ln();
    }
    let n_f = n as f64;
    let out = slice::from_raw_parts_mut(out_metrics, 2);
    out[0] = brier_sum / n_f;
    out[1] = ll_sum / n_f;
    0
}
