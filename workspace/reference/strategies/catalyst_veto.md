# Strategy: Asymmetric LLM Catalyst Veto

In `guarded_approval` mode, the LLM has **veto power only** on new `BUY` candidates.

## Disqualifying Red Flags (`decision: "VETO"`)
- Unplanned equity raise, private placement, or material share dilution (`emisjon`)
- Profit warning or lowered guidance
- Sudden CEO or CFO departure
- Regulatory investigation, major litigation, or trading halt
- Pending M&A buyout cap distorting trend dynamics

## Approval Threshold
Advances only when `decision == "CONFIRM"`, `confidence >= 0.70`, and `red_flags == []`. API timeouts or invalid JSON default to `VETO`.
