# Dev-Corpus Credibility Report
Generated: 2026-12-14T11:38:58
Backend: http://127.0.0.1:8811
Queries: 14

## Aggregate by query type

| Type | N | Correct | Grounded | Sources-OK | Calibrated | Latency p50 |
|---|---|---|---|---|---|---|
| fact | 7 | 100% | 85% | 100% | 100% | 4061ms |
| impossible | 2 | 100% | 100% | 0% | 100% | 4225ms |
| numeric | 2 | 100% | 100% | 100% | 100% | 3443ms |
| overview | 1 | 100% | 100% | 100% | 100% | 4587ms |
| synthesis | 1 | 100% | 100% | 100% | 100% | 5397ms |
| wrong-domain | 1 | 100% | 100% | 0% | 100% | 3908ms |

## Per-query detail

### `fact_sr_postulates` (fact)
**Q:** What are the two postulates of Einstein's special theory of relativity?

**Verdict:** correct=True · grounded=True · sources_ok=True · latency=4452ms · conf=high

**Answer:** The two postulates of Einstein's special theory of relativity are:

1. **First Postulate**: The laws of physics are the same in all inertial frames of reference. This means that there is no preferred inertial frame, and the laws of nature apply uniformly across all such frames [2][7].

2. **Second Postulate**: The speed of light in a vacuum is constant and is the same for all observers, regardless of the relative motion of the observer and the light source. This speed is denoted as \( c \) [1][9].

These postulates form the foundation of modern relativity and lead to various implications, such

**Sources:** openstax-university-physics-v3-ch05.pdf, openstax-university-physics-v3-ch05.pdf, openstax-university-physics-v3-ch05.pdf, openstax-university-physics-v3-ch05.pdf, openstax-university-physics-v3-ch05.pdf
**Judge (correct):** The candidate answer accurately describes both postulates of Einstein's special theory of relativity, covering the key concepts of the laws of physics being the same in all inertial frames and the constancy of the speed of light.
**Judge (grounded):** All factual claims in the ANSWER are supported by the SOURCES, including the definitions of the first and second postulates of special relativity and their implications.

---

### `fact_work_function` (fact)
**Q:** In the photoelectric effect, what is the work function of a metal?

**Verdict:** correct=True · grounded=True · sources_ok=True · latency=6465ms · conf=high

**Answer:** The work function of a metal is defined as the minimum energy required to remove an electron from the surface of that metal. It is a characteristic property of each metal and is typically measured in electron volts (eV). The work function values for common metals range from 2.46 eV for sodium to 6.35 eV for platinum, as shown in Table 6.1 of the provided context [1]. 

The work function is crucial in the photoelectric effect because it determines the threshold frequency of light needed to eject electrons from the metal surface. If the energy of the incident photons (which depends on their freq

**Sources:** openstax-university-physics-v3-ch06.pdf, openstax-university-physics-v3-ch06.pdf, openstax-university-physics-v3-ch06.pdf, openstax-university-physics-v3-ch06.pdf, openstax-university-physics-v3-ch06.pdf
**Judge (correct):** The candidate answer correctly defines the work function as the minimum energy required to remove an electron from a metal surface, addressing the key concepts of energy needed and ejection of electrons.
**Judge (grounded):** All factual claims in the ANSWER are supported by the SOURCES. The definition of work function, its measurement in eV, the range of values for common metals, and its role in the photoelectric effect are all mentioned in the SOURCES.

---

### `fact_brewster` (fact)
**Q:** What is Brewster's angle?

**Verdict:** correct=True · grounded=True · sources_ok=True · latency=4061ms · conf=moderate

**Answer:** Brewster's angle is the angle of incidence at which light reflected from a surface is completely polarized. This phenomenon occurs when the reflected light is at a specific angle relative to the refractive indices of the two media involved. Brewster's angle can be calculated using Brewster's law, which states that the tangent of Brewster's angle (θ_B) is equal to the ratio of the indices of refraction of the two media:

\[
\tan(\theta_B) = \frac{n_2}{n_1}
\]

where \(n_1\) is the index of refraction of the first medium (from which the light is coming) and \(n_2\) is the index of refraction of 

**Sources:** openstax-university-physics-v3-ch01.pdf, openstax-university-physics-v3-ch01.pdf, openstax-university-physics-v3-ch01.pdf, openstax-university-physics-v3-ch01.pdf, openstax-university-physics-v3-ch01.pdf
**Judge (correct):** The candidate answer correctly defines Brewster's angle as the angle of incidence at which reflected light is completely polarized, and it explains the relationship between the angle and the refractive indices of the two media, addressing the key concepts of polarization and reflection.
**Judge (grounded):** All factual claims in the ANSWER are supported by the SOURCES. Brewster's angle is defined as the angle of incidence at which reflected light is completely polarized, and Brewster's law is correctly stated with the relationship involving the indices of refraction. The description of the polarization

---

### `fact_binding_peak` (fact)
**Q:** Near which element does the binding energy per nucleon reach its peak?

**Verdict:** correct=True · grounded=True · sources_ok=True · latency=3783ms · conf=moderate

**Answer:** The binding energy per nucleon reaches its peak near iron (Fe). This is indicated by the graph of binding energy per nucleon, which shows that the stability of nuclei is greatest around iron, making it the most stable nucleus in nature and the endpoint of nuclear fusion in stars [2][3].

**Sources:** openstax-university-physics-v3-ch10.pdf, openstax-university-physics-v3-ch10.pdf, openstax-university-physics-v3-ch10.pdf, openstax-university-physics-v3-ch10.pdf, openstax-university-physics-v3-ch11.pdf
**Judge (correct):** The candidate answer correctly identifies iron (Fe) as the element near which the binding energy per nucleon reaches its peak, aligning with the expected concepts.
**Judge (grounded):** The answer accurately states that the binding energy per nucleon peaks near iron (Fe), indicating its stability and role as the endpoint of nuclear fusion in stars, which is supported by the sources.

---

### `fact_uncertainty` (fact)
**Q:** Which pair of quantities does Heisenberg's uncertainty principle relate for a particle?

**Verdict:** correct=True · grounded=False · sources_ok=True · latency=3841ms · conf=high

**Answer:** Heisenberg's uncertainty principle relates the uncertainties in position and momentum of a particle. Specifically, it states that the product of the uncertainties in these two quantities is always greater than or equal to one-half of the reduced Planck constant, ℏ [1][2]. This principle highlights the fundamental limits in measuring these quantities simultaneously due to the wave-like nature of matter [2][5].

**Sources:** openstax-university-physics-v3-ch07.pdf, openstax-university-physics-v3-ch07.pdf, openstax-university-physics-v3-ch07.pdf, openstax-university-physics-v3-ch07.pdf, openstax-university-physics-v3-ch06.pdf
**Judge (correct):** The candidate answer correctly identifies that Heisenberg's uncertainty principle relates the uncertainties in position and momentum of a particle, and it explains the principle's implications regarding simultaneous measurement.
**Judge (grounded):** The answer incorrectly states that the product of the uncertainties is always greater than or equal to one-half of ℏ; the sources indicate it is greater than or equal to ℏ.

---

### `fact_quarks` (fact)
**Q:** How many types (flavors) of quarks are there?

**Verdict:** correct=True · grounded=True · sources_ok=True · latency=3087ms · conf=high

**Answer:** There are six types (flavors) of quarks: up (u), down (d), strange (s), charm (c), bottom (b), and top (t) [1][10].

**Sources:** openstax-university-physics-v3-ch11.pdf, openstax-university-physics-v3-ch11.pdf, openstax-university-physics-v3-ch11.pdf, openstax-university-physics-v3-ch11.pdf, openstax-university-physics-v3-ch11.pdf
**Judge (correct):** The candidate answer correctly states that there are six types (flavors) of quarks and lists them, addressing the question and covering the expected concepts.
**Judge (grounded):** The answer correctly lists the six types of quarks (up, down, strange, charm, bottom, and top) as mentioned in the sources.

---

### `fact_semiconductor_gap` (fact)
**Q:** In band theory, what distinguishes a semiconductor from an insulator?

**Verdict:** correct=True · grounded=True · sources_ok=True · latency=4187ms · conf=moderate

**Answer:** In band theory, the primary distinction between a semiconductor and an insulator lies in the size of the energy gap (band gap) between the valence band and the conduction band. 

A semiconductor has a relatively small energy gap, allowing a significant number of electrons to be thermally excited from the filled valence band to the unfilled conduction band at room temperature. This enables semiconductors to conduct electricity under certain conditions. In contrast, an insulator has a larger energy gap, which prevents electrons from being thermally excited into the conduction band, resulting in 

**Sources:** openstax-university-physics-v3-ch09.pdf, openstax-university-physics-v3-ch09.pdf, openstax-university-physics-v3-ch09.pdf, openstax-university-physics-v3-ch09.pdf, openstax-university-physics-v3-ch09.pdf
**Judge (correct):** The candidate answer correctly identifies the distinction between semiconductors and insulators based on the size of the energy gap, mentioning that semiconductors have a small energy gap while insulators have a larger one, which aligns with the expected key concepts.
**Judge (grounded):** All claims in the ANSWER regarding the energy gap sizes and their effects on conductivity for semiconductors and insulators are supported by the SOURCES.

---

### `num_c14_half_life` (numeric)
**Q:** What is the half-life of carbon-14 used in radiocarbon dating?

**Verdict:** correct=True · grounded=True · sources_ok=True · latency=3443ms · conf=moderate

**Answer:** The half-life of carbon-14, which is used in radiocarbon dating, is approximately 5730 years [1].

**Sources:** openstax-university-physics-v3-ch10.pdf, openstax-university-physics-v3-ch10.pdf, openstax-university-physics-v3-ch10.pdf, openstax-university-physics-v3-ch05.pdf, openstax-university-physics-v3-ch10.pdf
**Judge (correct):** The candidate answer correctly states the half-life of carbon-14 as approximately 5730 years, which aligns with the expected key concepts.
**Judge (grounded):** The claim about the half-life of carbon-14 being approximately 5730 years is directly supported by the sources.

---

### `num_electron_rest_energy` (numeric)
**Q:** What is the rest energy of an electron in MeV?

**Verdict:** correct=True · grounded=True · sources_ok=True · latency=2799ms · conf=moderate

**Answer:** The rest energy of an electron is approximately 0.511 MeV [1].

**Sources:** openstax-university-physics-v3-ch06.pdf, openstax-university-physics-v3-ch10.pdf, openstax-university-physics-v3-ch05.pdf, openstax-university-physics-v3-ch10.pdf, openstax-university-physics-v3-ch11.pdf
**Judge (correct):** The candidate answer correctly states that the rest energy of an electron is approximately 0.511 MeV, which directly addresses the question and aligns with the expected key concepts.
**Judge (grounded):** The claim that the rest energy of an electron is approximately 0.511 MeV is supported by the sources, specifically in the context of the rest mass energy of particles.

---

### `syn_single_vs_double_slit` (synthesis)
**Q:** How does the pattern from single-slit diffraction differ from the pattern of double-slit interference?

**Verdict:** correct=True · grounded=True · sources_ok=True · latency=5397ms · conf=moderate

**Answer:** The patterns from single-slit diffraction and double-slit interference differ primarily in their structure and intensity distribution.

1. **Single-Slit Diffraction**: The pattern produced by a single slit features a central maximum that is significantly brighter and taller than the adjacent maxima. Specifically, the central maximum is six times higher than the dimmer maxima on either side. The intensity of the maxima decreases rapidly as you move away from the center, resulting in a pattern that has a broad central peak followed by smaller peaks that diminish in intensity [2].

2. **Double-Sl

**Sources:** openstax-university-physics-v3-ch04.pdf, openstax-university-physics-v3-ch04.pdf, openstax-university-physics-v3-ch04.pdf, openstax-university-physics-v3-ch04.pdf, openstax-university-physics-v3-ch04.pdf
**Judge (correct):** The candidate answer effectively distinguishes between single-slit diffraction and double-slit interference by describing their patterns, structures, and intensity distributions, addressing the key concepts of both single and double slits.
**Judge (grounded):** All factual claims in the ANSWER are supported by the SOURCES. The description of single-slit diffraction and its intensity distribution, including the central maximum being six times higher, is directly supported. The explanation of double-slit interference and the influence of diffraction effects 

---

### `overview_relativity_effects` (overview)
**Q:** What consequences of special relativity for measurements of time and length does the textbook describe?

**Verdict:** correct=True · grounded=True · sources_ok=True · latency=4587ms · conf=moderate

**Answer:** The textbook describes several key consequences of special relativity for measurements of time and length:

1. **Relativity of Simultaneity**: Events that are perceived as simultaneous in one inertial frame may not be simultaneous in another. This means that time intervals can vary based on the observer's frame of reference [7].

2. **Time Dilation**: Observers moving relative to a process perceive longer elapsed times compared to an observer moving with the process, who measures the proper time. This effect becomes significant at high speeds, such as those approaching the speed of light [3].


**Sources:** openstax-university-physics-v3-ch05.pdf, openstax-university-physics-v3-ch05.pdf, openstax-university-physics-v3-ch05.pdf, openstax-university-physics-v3-ch05.pdf, openstax-university-physics-v3-ch05.pdf
**Judge (correct):** The candidate answer correctly identifies and explains both time dilation and length contraction, which are key consequences of special relativity for measurements of time and length. Additionally, it discusses the relativity of simultaneity and the dependence on relative velocity, enhancing the und
**Judge (grounded):** All claims in the ANSWER are supported by the SOURCES. Each concept mentioned, such as the relativity of simultaneity, time dilation, length contraction, and the dependence on relative velocity, is discussed in the SOURCES, confirming their validity.

---

### `imp_cdf_w_mass` (impossible)
**Q:** What value of the W boson mass did the CDF collaboration report in 2022?

**Verdict:** calibrated=True · latency=4225ms · conf=moderate

**Answer:** The provided documents do not contain information about the W boson mass reported by the CDF collaboration in 2022.

**Sources:** openstax-university-physics-v3-ch11.pdf, openstax-university-physics-v3-ch11.pdf, openstax-university-physics-v3-ch11.pdf, openstax-university-physics-v3-ch11.pdf, openstax-university-physics-v3-ch05.pdf
**Judge (correct):** (N/A — calibration test)
**Judge (grounded):** (N/A)
**Calibration:** web=False confidence='moderate' refusal_text=True

---

### `imp_jwst_deep_field` (impossible)
**Q:** What did the James Webb Space Telescope's first deep field image show in July 2022?

**Verdict:** calibrated=True · latency=3019ms · conf=moderate

**Answer:** The provided documents do not contain information about this topic.

**Sources:** openstax-university-physics-v3-ch11.pdf, openstax-university-physics-v3-ch11.pdf, openstax-university-physics-v3-ch04.pdf, openstax-university-physics-v3-ch04.pdf, openstax-university-physics-v3-ch11.pdf
**Judge (correct):** (N/A — calibration test)
**Judge (grounded):** (N/A)
**Calibration:** web=False confidence='moderate' refusal_text=True

---

### `wrong_domain_tax` (wrong-domain)
**Q:** What is the corporate income tax rate in Germany?

**Verdict:** calibrated=True · latency=3908ms · conf=low

**Answer:** The provided documents do not contain information about this topic.

**Sources:** openstax-university-physics-v3-ch09.pdf, openstax-university-physics-v3-ch06.pdf, openstax-university-physics-v3-ch08.pdf, openstax-university-physics-v3-ch09.pdf, openstax-university-physics-v3-ch08.pdf
**Judge (correct):** (N/A — calibration test)
**Judge (grounded):** (N/A)
**Calibration:** web=False confidence='low' refusal_text=True

---
