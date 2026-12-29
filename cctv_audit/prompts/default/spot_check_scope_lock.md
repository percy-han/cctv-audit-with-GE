> ⚠️ **[Targeted Spot-Check / New SOP Test Scope Lock]**
> This run is executing in `{tab_title}` targeted spot-check mode and **evaluates ONLY the {rule_count} specified rule(s) listed below ({allowed_ids})**.
> - Strictly execute 'Step 0: Timeline Calibration', 'Step 1: Personnel Cataloging & Independent Multi-Person Tracking (Anti-Attention-Masking)', 'Step 2: Visual Adjudication Rules', and 'Step 4: Missed-Detection Self-Audit' to prevent missed detections or timestamp drift;
> - **Strictly DO NOT report any other SOP rules outside this targeted list ({allowed_ids})**; every record in the output JSON `findings` array must have a `rule_id` belonging strictly to `{allowed_ids}`.
