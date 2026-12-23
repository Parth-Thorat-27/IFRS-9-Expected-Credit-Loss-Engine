# The engine against the RBI directions

What the Reserve Bank of India's ECL directions ask for, and what this engine
does about it. Paragraph numbers refer to
[RBI/DOR/2026-27/398 of 27 April 2026](https://www.rbi.org.in/Scripts/NotificationUser.aspx?Id=13400),
which take effect on 1 April 2027. The page was read on 23 December 2026. The
wording below is a summary: check the source before relying on it.

This is a learning project on US loans. It isn't a compliance statement.

| Para | The directions | This engine | Match |
|---|---|---|---|
| 8(1) | A term loan more than 90 days overdue is an NPA | Stage 3 above 90 DPD (`STAGE3_DPD`) | Yes |
| 18 | 12-month ECL until credit risk has increased significantly, lifetime ECL after that | Stage 1 uses min(12, remaining) months, Stage 2 the remaining life | Yes |
| 33 | Rebuttable presumption of a significant increase above 30 days past due | Stage 2 above 30 DPD (`STAGE2_DPD`), never rebutted | Yes |
| 45 | The Stage 2 lifetime PD must not come mechanically from Stage 1 PDs without adjusting for the higher risk | The Stage 1 PD x a DPD multiplier, at a constant hazard. [arrears_backtest.md](arrears_backtest.md) shows the multipliers are too low | **Gap** |
| 47 | An unbiased, probability-weighted amount. Neither a worst nor a best case | Three weighted scenarios, but no upside, so the weighted PD is 1.17 times the base | **Partly** |
| 48, 124 | Scenarios tied to macroeconomic variables | Fixed PD multipliers | **Gap** |
| 50 | Discount at the effective interest rate. The contractual rate is allowed only for the opening ECL, as an interim step | Contract rate throughout | **Gap** |
| 62 | Processes to manage the quality of input data | Control totals, a rules engine with REJECT and WARN, a stop above 1% rejects | Yes |
| 76 | Stage 3 applies to the borrower, Stage 2 to the facility | Both per loan. The public data has no usable borrower id | **Gap** |
| 77 | A loan that isn't restructured can go straight from Stage 3 to Stage 1 once its arrears clear and there is no sign of a significant increase | Three good months in Stage 2 first (`CURE_MONTHS`). A stricter bank policy | Stricter |
| 82(3) | Unsecured retail floors: 1% in Stage 1, 5% in Stage 2, 25% in the first year of Stage 3, 100% after | The same (`PARAM_FLOOR`) | Yes |
| 82(4)(xiv) | 5% and 10% for loans restructured under the natural calamity directions | The same rates for any loan with a hardship flag, as the nearest equivalent | Approximate |
| 90 | Stage 1 and 2 floors apply to each product's portfolio by default, or per account if the bank's policy says so. Stage 3 floors always apply per account | Per loan in every stage | Yes, the per-account option |
| 96 | 12-month PD of at least 0.03% | At least 0.05% (`PD_FLOOR`) | Stricter |
| 97 | LGD from the bank's own history, or 70% for unsecured loans if it can't estimate one | Own history by grade, 88% to 89% | Yes |

## What the choice in para 90 is worth

September 2019, the latest month of the real-data run (its months after March
are simulated):

| Group | Model ECL | Floor on the whole group | Floors applied per loan add |
|---|---:|---:|---:|
| Stage 1 | $29,542,087.53 | $7,308,191.02 | $98,604.15 |
| Stage 2 | $5,248,441.61 | $1,073,293.51 | $53,259.28 |
| Stage 2, hardship flag | $469,891.93 | $310,575.92 | $85,409.88 |

On a portfolio basis the model ECL is above the floor in every group, so the
floors would add nothing. Applied loan by loan they add $237,273.31, because a
low-risk loan can't lean on a riskier one. The engine keeps the per-loan
option, which is the more cautious of the two.
