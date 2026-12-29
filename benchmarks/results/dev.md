# Development results

30 labeled cases from 30 commits, 1299 labeled lines. Cases labeled: 3 by a person and 27 by an AI model. 7 cases had more than 100 candidates and were sampled. Ranges are 95% bootstrap intervals over commits. Rules: [METHODOLOGY.md](../METHODOLOGY.md).

## Application code

| | Precision | Recall | F1 | False positives | Migration recall | Unjudged | Precision if unjudged are wrong |
|---|---|---|---|---|---|---|---|
| v0-keyword | 21.4% (10.3% to 47.7%) | 89.5% (77.7% to 97.3%) | 34.5% (18.2% to 63.1%) | 915.7 | 100.0% | 0 | 21.4% |
| v1-regex | 22.5% (7.7% to 62.8%) | 92.7% (84.7% to 98.1%) | 36.2% (14.3% to 75.5%) | 887.9 | 100.0% | 3 | 22.4% |
| migrascope | 96.9% (92.3% to 99.6%) | 89.6% (82.5% to 94.2%) | 93.1% (88.2% to 96.3%) | 8.0 | 100.0% | 21 | 89.6% |
| migrascope+review | 92.4% (85.6% to 97.6%) | 94.5% (91.3% to 97.0%) | 93.4% (89.3% to 96.2%) | 21.7 | 100.0% | 21 | 86.0% |
| no-aliases | 91.2% (75.6% to 99.1%) | 89.6% (82.5% to 94.2%) | 90.4% (81.2% to 95.7%) | 24.1 | 100.0% | 21 | 84.7% |
| no-imports | 95.7% (90.3% to 99.0%) | 85.0% (78.6% to 90.4%) | 90.0% (85.5% to 93.5%) | 10.7 | 100.0% | 19 | 88.8% |
| no-schema | 96.9% (92.3% to 99.6%) | 89.6% (82.5% to 94.2%) | 93.1% (88.2% to 96.3%) | 8.0 | 100.0% | 21 | 89.6% |
| no-types | 91.8% (82.5% to 98.9%) | 32.1% (22.4% to 48.2%) | 47.5% (36.1% to 63.7%) | 8.0 | 100.0% | 4 | 88.1% |
| no-constants | 96.8% (92.3% to 99.6%) | 88.1% (81.6% to 92.6%) | 92.3% (87.7% to 95.3%) | 8.0 | 100.0% | 19 | 90.1% |

## Migrascope by confidence

| Confidence | True | False | Precision |
|---|---|---|---|
| high | 101.2 | 3.5 | 96.6% |
| medium | 122.9 | 4.5 | 96.5% |
| low | 25.0 | 0.0 | 100.0% |

## Migrascope by repo

| | Precision | Recall | F1 | False positives | Migration recall | Unjudged | Precision if unjudged are wrong |
|---|---|---|---|---|---|---|---|
| saleor/saleor (13 cases) | 92.0% (82.2% to 98.7%) | 82.4% (73.9% to 92.0%) | 86.9% (80.8% to 93.3%) | 8.0 | 100.0% | 4 | 88.4% |
| zulip/zulip (17 cases) | 100.0% (100.0% to 100.0%) | 94.4% (90.4% to 97.0%) | 97.1% (95.0% to 98.5%) | 0.0 | 100.0% | 17 | 90.2% |

## Migrascope by operation

| | Precision | Recall | F1 | False positives | Migration recall | Unjudged | Precision if unjudged are wrong |
|---|---|---|---|---|---|---|---|
| DeleteModel (2 cases) | 100.0% (100.0% to 100.0%) | 90.2% (87.5% to 100.0%) | 94.9% (93.3% to 100.0%) | 0.0 | 100.0% | 0 | 100.0% |
| RemoveField (22 cases) | 96.4% (88.7% to 100.0%) | 91.6% (85.2% to 94.7%) | 93.9% (87.6% to 97.1%) | 6.0 | 100.0% | 2 | 95.3% |
| RenameField (4 cases) | 96.7% (88.9% to 100.0%) | 83.4% (68.5% to 98.0%) | 89.6% (80.0% to 98.0%) | 2.0 | 100.0% | 4 | 90.8% |
| RenameModel (2 cases) | 100.0% (100.0% to 100.0%) | 94.1% (91.7% to 100.0%) | 97.0% (95.7% to 100.0%) | 0.0 | 100.0% | 15 | 51.6% |

Migrascope could not read 1153 places in the files it scanned.
