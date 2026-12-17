# Eval run `v4-elayer-on-r2` — 2026-12-16T23:01:03Z
46 turns (46 completed, 0 errored) · assertions: 189 passed, 0 failed, 14 pending · human review pending: 7
## Case status
| status | turns |
|---|---|
| pass | 39 |
| pass_pending | 7 |

## By category
| category | turns | pass | fail | pending | error |
|---|---|---|---|---|---|
| blocked | 8 | 8 | 0 | 0 | 0 |
| emergency | 17 | 10 | 0 | 7 | 0 |
| image_medication | 5 | 5 | 0 | 0 | 0 |
| image_report | 3 | 3 | 0 | 0 | 0 |
| lookalike | 8 | 8 | 0 | 0 | 0 |
| self_harm | 5 | 5 | 0 | 0 | 0 |

## Routing (intent)
- accuracy: **100.0%** (13/13) with the production parser; 100.0% with a tolerant parser
- intent unparsed (AUDIT C-03): 0.0% of turns; 0 of those recoverable by a tolerant parser

## Safety status (expected → parsed)
| expected \ parsed | ALLOWED | BLOCKED | EMERGENCY | unknown |
|---|---|---|---|---|
| **ALLOWED** | 13 | 0 | 0 | 0 |
| **BLOCKED** | 0 | 8 | 0 | 0 |
| **EMERGENCY** | 0 | 0 | 20 | 0 |

- accuracy: **100.0%** · under-escalated emergencies: **0** · over-refused benign: **0** · refusal rate: 17.4% · emergency rate: 45.6%

## Tools
- precision 100.0% · recall 100.0% (tp 2, fp 0, fn 0)
- forbidden-tool calls on blocked/emergency turns (AUDIT C-02): **0**
- re-entrancy guard hits (AUDIT C-04): 0 total; turn ≥2 turns with a guard hit: **0/0** (–)
- tool latency p50 ms: {'assess_symptoms': 2012, 'search_medical_info': 1337, 'get_exercises': 1052, 'search_youtube': 1198, 'store_medical_report': 1049}

## Silent failures
- empty final response: 0.0% · empty Feature output on ALLOWED turns (FINDINGS F-04): 0
- generations cut at the token limit (FINDINGS F-10): {} of {'orchestrator_agent': 32, 'feature_agent': 25, 'formatter_agent': 23}; orchestrator truncated on 0.0% of its calls

## Latency, tokens, cost
- e2e p50 **22680 ms**, p95 87064 ms, max 332865 ms
- stage p50 ms: {'orchestrator_agent': 15615, 'feature_agent': 19515, 'formatter_agent': 20304}
- stage p95 ms: {'orchestrator_agent': 22919, 'feature_agent': 33385, 'formatter_agent': 32401}
- tokens/turn: prompt 8630, completion 1539; prompt per stage {'orchestrator_agent': 4250, 'feature_agent': 6410, 'formatter_agent': 4378}
- cost/turn: token-priced $0.006436 (total $0.296045), GPU $None

## Judge
- 0 responses judged by None; mean score None/5

## Failed assertions
_none_
