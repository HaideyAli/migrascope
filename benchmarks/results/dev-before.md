# Development results

30 labeled cases from 30 commits, 1299 labeled lines. Cases labeled: 3 by a person and 27 by an AI model. 7 cases had more than 100 candidates and were sampled. Ranges are 95% bootstrap intervals over commits. Rules: [METHODOLOGY.md](../METHODOLOGY.md).

## Application code

| | Precision | Recall | F1 | False positives | Migration recall | Unjudged | Precision if unjudged are wrong |
|---|---|---|---|---|---|---|---|
| v0-keyword | 21.4% (10.3% to 47.7%) | 89.5% (77.7% to 97.3%) | 34.5% (18.2% to 63.1%) | 915.7 | 100.0% | 0 | 21.4% |
| v1-regex | 22.5% (7.7% to 62.8%) | 92.7% (84.7% to 98.1%) | 36.2% (14.3% to 75.5%) | 887.9 | 100.0% | 3 | 22.4% |
| migrascope | 82.9% (64.6% to 94.3%) | 83.8% (75.2% to 89.6%) | 83.3% (71.3% to 90.5%) | 48.1 | 100.0% | 52 | 70.0% |
| migrascope+review | 80.2% (63.8% to 91.3%) | 88.4% (80.5% to 92.7%) | 84.1% (71.8% to 90.9%) | 60.7 | 100.0% | 52 | 68.6% |
| no-aliases | 78.4% (55.4% to 94.2%) | 83.8% (75.2% to 89.6%) | 81.0% (65.3% to 90.4%) | 64.1 | 100.0% | 52 | 66.7% |
| no-imports | 81.0% (61.7% to 94.0%) | 80.0% (72.1% to 86.0%) | 80.5% (68.1% to 88.3%) | 52.1 | 100.0% | 50 | 68.6% |
| no-schema | 82.9% (64.6% to 94.3%) | 83.8% (75.2% to 89.6%) | 83.3% (71.3% to 90.5%) | 48.1 | 100.0% | 52 | 70.0% |
| no-types | 63.1% (47.5% to 83.0%) | 28.1% (18.8% to 43.1%) | 38.9% (29.3% to 50.6%) | 45.7 | 100.0% | 37 | 48.6% |
| no-constants | 82.9% (64.6% to 94.3%) | 83.8% (75.2% to 89.6%) | 83.3% (71.3% to 90.5%) | 48.1 | 100.0% | 50 | 70.4% |

## Migrascope by confidence

| Confidence | True | False | Precision |
|---|---|---|---|
| high | 97.1 | 27.5 | 77.9% |
| medium | 109.9 | 4.5 | 96.1% |
| low | 26.0 | 16.1 | 61.8% |

## Migrascope by repo

| | Precision | Recall | F1 | False positives | Migration recall | Unjudged | Precision if unjudged are wrong |
|---|---|---|---|---|---|---|---|
| saleor/saleor (13 cases) | 78.9% (58.3% to 94.1%) | 77.0% (67.3% to 87.9%) | 77.9% (62.9% to 88.2%) | 23.0 | 100.0% | 8 | 73.5% |
| zulip/zulip (17 cases) | 85.4% (60.9% to 100.0%) | 88.3% (79.1% to 92.1%) | 86.9% (70.1% to 94.2%) | 25.1 | 100.0% | 44 | 68.1% |

## Migrascope by operation

| | Precision | Recall | F1 | False positives | Migration recall | Unjudged | Precision if unjudged are wrong |
|---|---|---|---|---|---|---|---|
| DeleteModel (2 cases) | 34.4% (30.8% to 50.0%) | 53.7% (50.0% to 66.7%) | 41.9% (38.1% to 57.1%) | 14.0 | 100.0% | 4 | 28.9% |
| RemoveField (22 cases) | 86.7% (63.7% to 99.0%) | 85.3% (75.9% to 89.6%) | 86.0% (70.6% to 93.2%) | 23.1 | 100.0% | 2 | 85.7% |
| RenameField (4 cases) | 96.7% (88.9% to 100.0%) | 83.4% (68.5% to 98.0%) | 89.6% (80.0% to 98.0%) | 2.0 | 100.0% | 4 | 90.8% |
| RenameModel (2 cases) | 64.0% (55.6% to 68.8%) | 94.1% (91.7% to 100.0%) | 76.2% (71.4% to 78.6%) | 9.0 | 100.0% | 42 | 23.9% |

Migrascope could not read 1208 places in the files it scanned.
