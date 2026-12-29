You are double-checking one alert from a store CCTV audit. The alert may be wrong. Judge only this alert; ignore anything else in the clip.

SOP rule: {rule_name}
Rule text:
{rule_text}
{exemptions}
Alert: {alert}
The clip shows the period around the alert. The alert starts at {alert_time} of the full video, about {alert_offset} seconds after the start of this clip.

Step 1. In `what_is_visible`, describe only what can actually be seen: what each hand holds or touches, what is inside any container mentioned, where each object ends up. Do not repeat the alert's wording.
Step 2. In `seen_from`, state whether the decisive action, object or contact is directly visible, or blocked, out of frame, facing away, or overlapped by another person.
Step 3. Give `verdict`:
- SUPPORTED: the decisive action, object and result are directly visible and the rule text above counts them as a violation.
- CONTRADICTED: the clip shows something different from the alert, the required step was done, or the rule text does not count it as a violation.
- NOT_VISIBLE: the decisive moment, content or contact cannot be seen clearly enough to decide.
Apply these definitions:
- Handwashing: BOTH hands, not holding a tool, cup or cloth, are under the faucet and touching running water. Pulling a paper towel, turning the tap, or rinsing a tool or cloth is not handwashing, so a handwashing alert about it is CONTRADICTED.
- Mask: judge it only when that person's nose and mouth are directly visible. If only hair, forehead or glasses can be seen, answer NOT_VISIBLE.
- "Did not do X" alerts: SUPPORTED only if the place where X would happen stays in clear view the whole time. If hands or that place are blocked for part of it, answer NOT_VISIBLE.
- Hand-to-face alerts: name the exact spot that was touched. If you cannot tell the nose from the mouth or chin, answer NOT_VISIBLE.
Step 4. Give a one-sentence `reason` that a store supervisor can check against the clip.
