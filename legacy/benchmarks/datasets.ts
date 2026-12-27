import type { RsymStoreInput } from '../src/core/types.js';

export interface BenchmarkDataset {
  id: string;
  label: string;
  fullRawSourceTokens: number;
  records: RsymStoreInput[];
  queries: Array<{
    label: string;
    query: string;
    expectedSourceId: string;
    needsExpandInPractice: boolean;
  }>;
}

export const ENOKI_BENCHMARK_DATASET: BenchmarkDataset = {
  id: 'enoki_bioelectric',
  label: 'Project ENOKI (7-Channel Fungal Bio-Electric Notes)',
  fullRawSourceTokens: 2140,
  records: [
    {
      title: 'Project ENOKI — 7-Channel Extracellular Fungal Voltage Recording',
      project: 'ENOKI',
      sourceId: 'dataset_001',
      domain: 'bioelectric',
      tier: 'durable',
      metadata: {
        SPECIES: 'Flammulina velutipes',
        CHANNELS: '7',
        DATA: 'extracellular voltage',
      },
      observations: [
        'CH5_6 <-> CH7_8: positive correlation (r > 0.62 after Shell 0 SVD drift removal)',
        'CH7_8 <-> CH13_14: negative correlation across localized spike bursts',
      ],
      constraints: ['electrical activity != proof of awareness'],
      openTasks: ['investigate temporal dependencies'],
      canonicalText: [
        'Canonical Experiment Log — Project ENOKI (Source: dataset_001)',
        'Organism: Flammulina velutipes fruiting body & mycelial colonised substrate.',
        'Hardware: Pico ADC-24 differential logger, 7 active extracellular electrode pairs (CH1_2..CH13_14) in mV.',
        'Signal Separation: Shell 0 thin SVD removes slow moisture/temperature baseline drift without distorting localized spikes in Shell 1 and Shell 2.',
        'Pairwise Correlations: CH5_6 <-> CH7_8 shows consistent positive correlation (r > 0.62); CH7_8 <-> CH13_14 shows inverted phase / negative correlation during bursts.',
        'Epistemic Boundary: electrical activity != proof of awareness. Treat voltage trains strictly as bio-electric signal regimes.',
        'Open Task: investigate temporal dependencies (cross-correlation lag spectra and transfer entropy) across 96-sample windows.',
      ].join('\n'),
    },
    {
      title: 'Time-Shuffled Null-Control Baseline Protocol',
      project: 'ENOKI_CTRL',
      sourceId: 'exp_null_002',
      domain: 'bioelectric',
      tier: 'durable',
      metadata: {
        METHOD: 'per-channel Fisher-Yates temporal permutation',
        INVARIANT: 'exact per-channel mean & variance preserved',
      },
      observations: [
        'Shuffling destroys cross-channel lag structure while keeping marginal mV histograms identical',
        'Shell 1 explained variance collapses on shuffled controls when original spikes are temporally coherent',
      ],
      constraints: ['compare every empirical burst against time-shuffled null control'],
      openTasks: ['automate 100-seed permutation p-value summary'],
      canonicalText: [
        'Canonical Method Note — Deterministic Time-Shuffled Null Control (Source: exp_null_002)',
        'For each channel column c in [0..D-1], apply a deterministic Fisher-Yates shuffle independently across time rows [0..N-1].',
        'Per-channel mean, variance, min, and max stay invariant (<1e-5) while temporal autocorrelation and phase lag are destroyed.',
        'Constraint: compare every empirical burst against time-shuffled null control before claiming structural significance.',
      ].join('\n'),
    },
  ],
  queries: [
    {
      label: 'ENOKI Channel Correlations',
      query: 'Flammulina velutipes CH5_6 CH7_8 correlation and constraints',
      expectedSourceId: 'dataset_001',
      needsExpandInPractice: false,
    },
    {
      label: 'Null Control Method',
      query: 'Fisher-Yates time-shuffled null control variance invariant',
      expectedSourceId: 'exp_null_002',
      needsExpandInPractice: true,
    },
  ],
};

/**
 * Real-world 37-page scientific paper benchmark:
 * David H. Wolpert (2025), "What computer science has to say about the simulation hypothesis",
 * J. Phys. Complex. 6, 045010 (DOI: 10.1088/2632-072X/ae1e50).
 * Measured full-PDF baseline: 37 pages, 178,461 chars, 33,983 words, 45,277 BPE tokens.
 */
export const WOLPERT_2025_BENCHMARK_DATASET: BenchmarkDataset = {
  id: 'wolpert_2025_37pp',
  label: 'Wolpert (2025) — 37-Page Simulation Hypothesis Paper',
  fullRawSourceTokens: 45277,
  records: [
    {
      title: 'Sec 1-2: Formal Universe V=W×N, PCT, RPCT & Newtonian Vacuum Computer',
      project: 'WOLP_FW',
      sourceId: 'wolpert_sec1_2_pct_rpct',
      metadata: {
        PAPER: 'Wolpert (2025) J. Phys. Complex. 6 045010',
        SECTIONS: 'Sec 1-2 (pp. 1-11)',
      },
      observations: [
        'Def 1-2 (Simulate / Free Simulation): maps (dt\', w\'0, n\'0) to (tau, omega, eta) so N_bar holds <g\'(dt\', w\'0, n\'0)> for t >= tau',
        'Def 3 (PCT): g is computable; Def 4 (RPCT / Pristine RPCT): N executes any halting T^k(y)',
        'Sec 2.6: Newtonian point-mass vacuum construction satisfies both PCT and RPCT without infinite real-number readout',
      ],
      constraints: [
        'does NOT assume PCT or RPCT hold in our physical Universe',
        'restricted to deterministic classical Turing machines',
      ],
      openTasks: ['extend PCT/RPCT coupling to stochastic, relativistic, and quantum laws'],
      canonicalText: [
        'Wolpert (2025), Sections 1–2 (pp. 1–11, DOI 10.1088/2632-072X/ae1e50).',
        'Universe V = W x N with finite environment W and physical computer N = N_bar x R (tape B*, finite register R) evolving via deterministic g(t, w0, n0).',
        'Def 1–4 define Simulation, Free Simulation, Physical Church-Turing Thesis (PCT), and Reverse PCT (RPCT / Pristine RPCT).',
        'Sec 2.6 constructs a Newtonian point-mass vacuum model proving universes obeying both PCT and RPCT exist.',
        'Constraints: does NOT assume PCT or RPCT hold in our physical Universe; restricted to deterministic classical Turing machines; countably infinite PCT universes forbid a uniform probability distribution.',
      ].join('\n'),
    },
    {
      title: 'Sec 3-4: Simulation Lemma (Lemma 1) & Self-Simulation via Kleene Second Recursion Theorem (Lemma 2)',
      project: 'WOLP_SIM',
      sourceId: 'wolpert_sec3_4_kleene_selfsim',
      metadata: {
        PAPER: 'Wolpert (2025) J. Phys. Complex. 6 045010',
        SECTIONS: 'Sec 3-4 & App B (pp. 11-16, 30-31)',
      },
      observations: [
        'Lemma 1 (Simulation Lemma): RPCT host V can simulate any PCT target V\'',
        'Lemma 2 (Self-Simulation Lemma): PCT + pristine RPCT guarantees computable n* = S(dt) with T^{n*}(w0) = g(dt, w0, n*)',
        'App B Theorem 5 (Kleene Second Recursion Theorem) resolves self-reference without infinite regress',
      ],
      constraints: [
        'self-simulation does NOT require infinite regress or infinite computer',
        'distinguished from Von Neumann constructor and spatial copies',
      ],
      openTasks: ['characterize algorithmic complexity of constructing S(dt)'],
      canonicalText: [
        'Wolpert (2025), Sections 3–4 & Appendix B (pp. 11–16, 30–31).',
        'Lemma 1 proves any RPCT universe simulates any PCT universe. Setting V = V\' naively triggers circular fixed-point n\' := N_hat(k, <dt\', w\', n\'>).',
        'Lemma 2 applies Kleene\'s second recursion theorem (total recursion form, App B Theorem 5) to total computable f(n, w0) = g(dt, w0, n), yielding a finite computable program n* = S(dt) that freely self-simulates V in finite time.',
        'Constraints: self-simulation does NOT require infinite regress or infinite computer; distinguished from Von Neumann constructor and spatial copies.',
      ].join('\n'),
    },
    {
      title: 'Sec 5: Necessity of Time Delay (Lemma 3), Markovian Shielding & Nested Cheating',
      project: 'WOLP_TIME',
      sourceId: 'wolpert_sec5_delay_shielding',
      metadata: {
        PAPER: 'Wolpert (2025) J. Phys. Complex. 6 045010',
        SECTIONS: 'Sec 5 (pp. 16-20)',
      },
      observations: [
        'Lemma 3: strict time delay T(dt, w0, S(dt)) > dt proved by contradiction via prefix length |<w_dt, n_dt>| > |n_dt|',
        'Def 5-6 (Markovian & Shielded after k) block trivial peeking cheating (Ex 2)',
        'Ex 3-4 (counter-wait & greedy nested self-simulation) permit subtle partial subsequence cheating',
      ],
      constraints: [
        'strict time delay T(dt) > dt required whenever |W| > 1',
        'register state R cannot be absorbed into W without breaking shielding',
      ],
      openTasks: ['bound asymptotic slowdown ratio T(dt)/dt and nested simulation density D(w0, n0)'],
      canonicalText: [
        'Wolpert (2025), Section 5 (pp. 16–20).',
        'Lemma 3 proves T(dt, w0, S(dt)) > dt strictly whenever |W| > 1, since finishing by dt would force tape n_dt to hold prefix encoding <w_dt, n_dt> of strictly larger length.',
        'Defs 5–6 define Markovian dynamics and physical shielding after step k to block trivial peeking at w_dt (Ex 2), though Ex 3–4 show residual subsequence shortcuts remain.',
        'Constraints: strict time delay T(dt) > dt required whenever |W| > 1; register state R cannot be absorbed into W without breaking shielding.',
      ].join('\n'),
    },
    {
      title: 'Sec 6: Identity Duality ("Who Am I?") & Fully Homomorphic Encryption (FHE)',
      project: 'WOLP_FHE',
      sourceId: 'wolpert_sec6_identity_fhe',
      metadata: {
        PAPER: 'Wolpert (2025) J. Phys. Complex. 6 045010',
        SECTIONS: 'Sec 6 (pp. 20-22)',
      },
      observations: [
        'Sec 6.1 ("Who am I?"): self-simulation makes you both controller and simulated instance; goes beyond Ship of Theseus',
        'Sec 6.2 (FHE): simulated inhabitants cannot tell encrypted physical laws from plaintext',
        'Losing the FHE decryption key keeps simulation internally exact while externally indistinguishable from noise',
      ],
      constraints: [
        'no physical test distinguishes controller from simulated instance',
        'FHE simulation stays accurate even if simulator loses decryption key',
      ],
      openTasks: ['link FHE observational noise to Kolmogorov complexity and Chaitin incompleteness'],
      canonicalText: [
        'Wolpert (2025), Section 6 (pp. 20–22).',
        'Sec 6.1 examines identity duality under self-simulation: you are simultaneously controller and time-delayed simulated instance, with no conceivable physical test distinguishing which is primary.',
        'Sec 6.2 shows Fully Homomorphic Encryption allows running exact physical simulations over ciphertext; even if the simulator loses the decryption key, internal physics stays exact while external tape state resembles noise.',
        'Constraints: no physical test distinguishes controller from simulated instance; FHE simulation stays accurate even if simulator loses decryption key.',
      ].join('\n'),
    },
    {
      title: 'Sec 7: Simulation Graphs, Transitivity (Lemma 4), Weak RPCT & Cantor Measure Impossibility',
      project: 'WOLP_GRP',
      sourceId: 'wolpert_sec7_graphs_cantor',
      metadata: {
        PAPER: 'Wolpert (2025) J. Phys. Complex. 6 045010',
        SECTIONS: 'Sec 7 (pp. 22-26)',
      },
      observations: [
        'Lemma 4 (Transitivity): V -> V\' and V\' -> V\'\' implies V -> V\'\'',
        'Graph Gamma allows self-loops, mutual 2-cycles ("one step removed"), and infinite program degeneracy',
        'Sec 7.4 (Weak RPCT): only program subset K containing g\' or S(dt) is needed',
      ],
      constraints: [
        'no uniform or Cantor probability measure over countably infinite PCT universes',
        'simulation graph allows mutual 2-cycles and is not a partial order',
      ],
      openTasks: ['classify time-ordered acyclic speedup graphs vs spiraling chains'],
      canonicalText: [
        'Wolpert (2025), Section 7 (pp. 22–26).',
        'Lemma 4 establishes transitivity of simulation. The bare simulation graph Gamma admits self-loops, arbitrary fan-out/fan-in, and mutual 2-cycles, forming only a preorder on self-simulating single-edge subsets.',
        'Therefore neither a uniform distribution nor a Cantor ("fair coin") measure exists over PCT universes.',
        'Sec 7.4 introduces Weak RPCT requiring only a program subset K rather than full Turing universality.',
      ].join('\n'),
    },
    {
      title: 'Sec 8: Rice Theorem — 8 Formal Undecidability Results & Finite-Horizon Splitting',
      project: 'WOLP_RICE',
      sourceId: 'wolpert_sec8_rice_undecidable',
      metadata: {
        PAPER: 'Wolpert (2025) J. Phys. Complex. 6 045010',
        SECTIONS: 'Sec 8 & App B (pp. 26-28, 31)',
      },
      observations: [
        'Rice theorem proves undecidable: target sets simulated by V, host sets simulating V\', and pairs (V, V\')',
        '8 undecidable properties: RPCT membership, self-simulation, mutual 2-cycles, S(dt) for all dt, and time-ordered S(dt)',
        'Finite-horizon splitting (property 6): undecidable whether self-simulation holds for dt <= k then diverges for dt > k',
      ],
      constraints: [
        'cannot decide whether a universe obeys RPCT or self-simulates',
        'cannot rule out finite-horizon self-simulation splitting after future time k',
      ],
      openTasks: ['identify decidable bounded subclasses of physical laws'],
      canonicalText: [
        'Wolpert (2025), Section 8 & Appendix B (pp. 26–28, 31).',
        'By Rice\'s theorem, non-trivial semantic properties of computable physical laws are formally undecidable.',
        'Eight numbered properties are proved undecidable, including RPCT, self-simulation, mutual simulation, exact S(dt), and finite-horizon splitting where self-simulation holds up to horizon k and diverges afterward.',
        'Constraints: cannot decide whether a universe obeys RPCT or self-simulates; cannot rule out finite-horizon self-simulation splitting after future time k.',
      ].join('\n'),
    },
    {
      title: 'Sec 9-10 & Appendices: Refuting Carroll, Complexity Open Problems & Quantum No-Cloning',
      project: 'WOLP_DISC',
      sourceId: 'wolpert_sec9_10_carroll_open',
      metadata: {
        PAPER: 'Wolpert (2025) J. Phys. Complex. 6 045010',
        SECTIONS: 'Sec 9-10 & App C-F (pp. 28-37)',
      },
      observations: [
        'Sec 10: Lemma 2 refutes Carroll [17] assumption that each nested simulation level must be strictly weaker',
        'Infinite indistinguishable nested instances make probability tallies ("we are simulated") ill-defined (App E)',
        'Open physics problem: does quantum no-cloning block quantum self-simulation?',
      ],
      constraints: [
        'nested simulation levels need NOT be computationally weaker (refutes Carroll)',
        'dt is an external parameter not a physical variable inside V',
      ],
      openTasks: ['test whether quantum no-cloning blocks quantum self-simulation'],
      canonicalText: [
        'Wolpert (2025), Sections 9–10 & Appendices C–F (pp. 28–37).',
        'Lemma 2 refutes Carroll\'s assumption that nested simulations lose computational power at each level (they pay only a strict time delay per Lemma 3).',
        'App C clarifies dt is an external specification parameter, not a physical variable inside V; App E critiques philosophy probability tallies.',
        'Open questions include quantum no-cloning, slowdown scaling, approximate/average-case simulation, and nested time density D(w0, n0).',
      ].join('\n'),
    },
  ],
  queries: [
    {
      label: 'Self-Simulation & Kleene',
      query: 'How does Kleene second recursion theorem prove self-simulation Lemma 2 without infinite regress?',
      expectedSourceId: 'wolpert_sec3_4_kleene_selfsim',
      needsExpandInPractice: false,
    },
    {
      label: 'Time Delay & Shielding',
      query: 'Why does Lemma 3 require strict time delay and how does Markovian shielding stop peeking cheating?',
      expectedSourceId: 'wolpert_sec5_delay_shielding',
      needsExpandInPractice: true,
    },
    {
      label: 'Rice Undecidability',
      query: 'What does Rice theorem prove is undecidable about RPCT and finite-horizon splitting after time k?',
      expectedSourceId: 'wolpert_sec8_rice_undecidable',
      needsExpandInPractice: false,
    },
    {
      label: 'FHE & Identity',
      query: 'Under Fully Homomorphic Encryption with lost decryption key who am I controller vs simulated?',
      expectedSourceId: 'wolpert_sec6_identity_fhe',
      needsExpandInPractice: false,
    },
    {
      label: 'Probability & Carroll',
      query: 'How does self-simulation refute Carroll weaker levels assumption and what quantum no-cloning open problems remain?',
      expectedSourceId: 'wolpert_sec9_10_carroll_open',
      needsExpandInPractice: true,
    },
  ],
};
