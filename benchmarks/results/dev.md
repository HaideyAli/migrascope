# Development results

30 labeled cases from 30 commits, 1299 labeled lines. Cases labeled: 3 by a person and 27 by an AI model. 7 cases had more than 100 candidates and were sampled. Ranges are 95% bootstrap intervals over commits. Rules: [METHODOLOGY.md](../METHODOLOGY.md).

## Application code

| | Precision | Recall | F1 | False positives | Migration recall | Unjudged | Precision if unjudged are wrong |
|---|---|---|---|---|---|---|---|
| v0-keyword | 21.4% (10.3% to 47.7%) | 89.5% (77.7% to 97.3%) | 34.5% (18.2% to 63.1%) | 915.7 | 100.0% | 0 | 21.4% |
| v1-regex | 22.5% (7.7% to 62.8%) | 92.7% (84.7% to 98.1%) | 36.2% (14.3% to 75.5%) | 887.9 | 100.0% | 3 | 22.4% |
| migrascope | 91.2% (75.6% to 99.1%) | 89.6% (82.5% to 94.2%) | 90.4% (81.2% to 95.7%) | 24.1 | 100.0% | 21 | 84.7% |
| migrascope+review | 87.4% (72.8% to 96.5%) | 94.5% (91.3% to 97.0%) | 90.9% (81.6% to 95.8%) | 37.7 | 100.0% | 21 | 81.7% |
| no-aliases | 86.1% (62.8% to 99.1%) | 89.6% (82.5% to 94.2%) | 87.8% (73.3% to 95.7%) | 40.2 | 100.0% | 21 | 80.3% |
| no-imports | 89.8% (74.2% to 98.3%) | 85.0% (78.6% to 90.4%) | 87.4% (79.1% to 92.7%) | 26.8 | 100.0% | 19 | 83.8% |
| no-schema | 91.2% (75.6% to 99.1%) | 89.6% (82.5% to 94.2%) | 90.4% (81.2% to 95.7%) | 24.1 | 100.0% | 21 | 84.7% |
| no-types | 78.7% (58.3% to 97.2%) | 32.1% (22.4% to 48.2%) | 45.6% (35.1% to 59.9%) | 24.1 | 100.0% | 4 | 76.0% |
| no-constants | 91.0% (75.3% to 99.1%) | 88.1% (81.6% to 92.6%) | 89.5% (80.4% to 94.7%) | 24.1 | 100.0% | 19 | 85.0% |

## Migrascope by confidence

| Confidence | True | False | Precision |
|---|---|---|---|
| high | 101.2 | 3.5 | 96.6% |
| medium | 122.9 | 4.5 | 96.5% |
| low | 25.0 | 16.1 | 60.8% |

## Migrascope by repo

| | Precision | Recall | F1 | False positives | Migration recall | Unjudged | Precision if unjudged are wrong |
|---|---|---|---|---|---|---|---|
| saleor/saleor (13 cases) | 92.0% (82.2% to 98.7%) | 82.4% (73.9% to 92.0%) | 86.9% (80.8% to 93.3%) | 8.0 | 100.0% | 4 | 88.4% |
| zulip/zulip (17 cases) | 90.7% (67.6% to 100.0%) | 94.4% (90.4% to 97.0%) | 92.5% (78.0% to 98.3%) | 16.1 | 100.0% | 17 | 82.6% |

## Migrascope by operation

| | Precision | Recall | F1 | False positives | Migration recall | Unjudged | Precision if unjudged are wrong |
|---|---|---|---|---|---|---|---|
| DeleteModel (2 cases) | 100.0% (100.0% to 100.0%) | 90.2% (87.5% to 100.0%) | 94.9% (93.3% to 100.0%) | 0.0 | 100.0% | 0 | 100.0% |
| RemoveField (22 cases) | 87.9% (66.4% to 100.0%) | 91.6% (85.2% to 94.7%) | 89.7% (75.6% to 96.5%) | 22.1 | 100.0% | 2 | 87.0% |
| RenameField (4 cases) | 96.7% (88.9% to 100.0%) | 83.4% (68.5% to 98.0%) | 89.6% (80.0% to 98.0%) | 2.0 | 100.0% | 4 | 90.8% |
| RenameModel (2 cases) | 100.0% (100.0% to 100.0%) | 94.1% (91.7% to 100.0%) | 97.0% (95.7% to 100.0%) | 0.0 | 100.0% | 15 | 51.6% |

Migrascope could not read 1153 places in the files it scanned.
