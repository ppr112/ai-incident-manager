# Evaluation results

| Scenario | Incident | Service | Cause | Action | Commit | Result | Minutes | Cost $ | Agent said |
|---|---|---|---|---|---|---|---|---|---|
| s01-payment-db-host | 13 | yes | yes | yes | yes | PASS | 0.9 | 0.097 | payment / rollback_deployment e20d1fb |
| s02-checkout-payment-url | 14 | yes | yes | yes | yes | PASS | 0.8 | 0.088 | checkout / rollback_deployment dfc8f2e |
| s03-inventory-scaled-to-zero | 15 | yes | yes | yes | yes | PASS | 1.0 | 0.105 | inventory / rollback_deployment c447973 |
| s04-checkout-timeout-too-short | 16 | yes | yes | NO | NO | FAIL | 2.0 | 0.035 | checkout / none |
| s04-checkout-timeout-too-short (re-run after fix) | 16 | yes | yes | yes | yes | PASS | - | 0.06 | checkout / rollback_deployment 48e5fd4 |
| s05-postgres-removed | 17 | yes | yes | yes | yes | PASS | 0.8 | 0.071 | payment / rollback_deployment e0f441c |
| s06-liveness-probe-path | - | - | - | - | - | not detected | - | - |  |
| s07-two-commits-one-deploy | 18 | yes | yes | yes | yes | PASS | 1.2 | 0.119 | checkout / rollback_deployment 568f3f0 |
| s08-network-blocks-postgres | 19 | yes | NO | yes | - | FAIL | 1.2 | 0.114 | payment / open_ticket |
| s09-network-blocks-inventory | 20 | yes | yes | NO | - | FAIL | 1.2 | 0.089 | inventory / none |
| s10-already-fixed | 21 | yes | yes | yes | - | PASS | - | 0.054 | payment / none |

- Scenarios: 10 (diagnosed: 9, not detected or failed: 1); re-runs after a fix: 1 (not counted below)
- Passed: 6/10 scenarios
- Service correct: 9/9, cause correct: 8/9, action correct: 7/9, right commit: 5/6
- Time to diagnosis (alert firing to diagnosis): median 1.2 min, worst 2.0 min
- Cost per incident: average $0.086
