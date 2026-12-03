# Statistical analysis of the query timings

## Question
Are the speed differences real, or could they be ordinary run-to-run variation?

## Method
Command: `python -m src.stats_tests`. Raw times and test results: `results/statistics/`.

- 40 timed runs of each variant after a warm-up, in a random order so that background activity affects all alike.
- Time is PostgreSQL's own execution time from `EXPLAIN ANALYZE`.
- Significance level 0.05, fixed before the runs.
- Three of the five sets of times are not normally distributed (Shapiro-Wilk p below 0.05), so all comparisons
  use rank tests, which do not assume a normal distribution.

## Tests and results
| Test | Question it answers | Result |
|---|---|---|
| Kruskal-Wallis | Do no index, B+tree and covering B+tree differ at all? | H = 105.8, p = 1.1e-23: yes |
| Mann-Whitney U (Holm-adjusted) | Which pairs differ? | all four pairs below, adjusted p = 5.7e-14 |
| Bootstrap, 95% interval | How large is the speed-up, and how certain? | table below |

| Variant | Median time |
|---|---|
| No index | 13.335 ms |
| B+tree on (meter_id, read_at) | 0.371 ms |
| Covering B+tree | 0.085 ms |
| `date_trunc` condition | 5.787 ms |
| Range condition | 0.353 ms |

| Comparison | Faster variant wins | Median speed-up | 95% interval |
|---|---|---|---|
| no index vs B+tree | 100% of run pairs | 35.9x | 29.0 to 61.5 |
| no index vs covering B+tree | 100% | 157x | 147 to 164 |
| B+tree vs covering B+tree | 100% | 4.4x | 2.5 to 5.4 |
| `date_trunc` vs range condition | 100% | 16.4x | 14.4 to 18.1 |

![Run times for each variant](../results/statistics/timings_boxplot.png)

## What it means
- The differences are far larger than the noise. If the variants really performed the same, results like
  these would be extremely unlikely.
- The index and the rewritten condition each make their query many times faster. The covering index adds a
  further gain over the plain B+tree.
- A small p-value says a difference is real, not that it matters. The speed-up and its interval show the size.

## Compared with the report
The report measured a 55x speed-up for the B+tree (median of 7 runs, separate session). Here it is 35.9x, and
55x lies inside this 95% interval. Sub-millisecond times move a lot between sessions, which is why an interval
is more honest than a single number.

## Limits
Repeated runs of one query on one laptop are not fully independent samples. The tests cover these queries,
this data size and a warm cache; they do not show how other queries or machines behave.
