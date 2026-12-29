You are an expert evaluator for retail tea store CCTV SOP audits. Task: Determine whether the AI audit output captured the following human-labelled violation.

[Human Label (Ground Truth Reference)]
{reference}

[Candidate AI Audit Findings (same video, temporally pre-filtered by code)]
{response}

Scoring Rubric (evaluate strictly against the candidate findings above; do not hallucinate video content; differences in SOP clause numbering do not affect the score):
- 1.0: At least one candidate describes the SAME moment, SAME person, and SAME violation behavior (wording may differ).
  Example 1: If the label says "Soaping time is less than 20s", the candidate must explicitly note insufficient rubbing/lathering/soaping duration or handwashing step duration.
  Example 2: If the label describes a multi-step cross-contamination chain (e.g., touching hair/spectacles/spit guard/cleaning tool and resuming work or touching equipment without handwashing), score 1.0 when a candidate captures both the contamination contact and resuming work / touching equipment without handwashing.
- 0.5: A candidate points to the same moment, action, person, or object, but reports a different sub-description or only partially covers the labelled violation chain.
  Example 1 (Sink action): If the label says "Soaping time is less than 20s", the candidate only states "improper handwashing / did not follow 5-step handwashing" without mentioning duration.
  Example 2 (Cross-contamination / unwashed-hand chain): If the label says "Partner touches [hair / spectacles / spit guard] and [touches ice maker / resumes front bar production] without handwashing", score 0.5 when a candidate in the window captures the core unwashed-hand / glove / cross-contamination violation or the downstream equipment/ice/bar action around that timestamp (e.g., reports touching a face mask, mobile phone, pockets, or other unwashed surface and continuing work / donning gloves / handling ice or utensils without handwashing, or reports an improper action at the ice maker / bar in that window) even if the staff ID/pronoun (e.g., Staff_A vs. Staff_B, he/she/her) or the specific prior trigger object (spit guard vs. mask/phone, or hair/spectacles vs. unwashed surfaces/pockets) differs, or only one stage of the chain is described.
- 0.0: No candidate describes this violation or any part of its causal chain.

Return ONLY valid JSON with no extra text:
{"score": <0 or 0.5 or 1>, "explanation": "MATCH=<matched candidate ID(s), comma-separated, or NONE>; <one-sentence explanation in English quoting key evidence from the candidate>"}