from filings_library.supplemental_income import eps_profit, parent_and_coupons, comparative_book


def test_parent_profit_requires_dated_coupon_and_matching_parent_amount():
    balance = """| million EUR | | 30 Sep. 28 | 31 Dec. 27 | 30 Sep. 27 |
| Net income for the period attributable to Bank's Shareholders | | 100.1 | 150.2 | 70.3 |"""
    apm = """| ALTERNATIVE PERFORMANCE MEASURES | million EUR |
| 3) Return on average equity (ROE) |
| | 9M28 | 9M27 |
| Net income (1) | 100 | 70 |
| Coupons on AT1 Instruments (2) | 6 | 5 |"""
    assert parent_and_coupons(balance, apm, 2028, 3) == (100.1, 70.3, 6, 5, 150.2)
    for bad in (apm.replace("9M27", "9M26"), apm.replace("100", "111"), apm.replace("6", "-")):
        assert parent_and_coupons(balance, bad, 2028, 3) is None


def test_eps_bridges_must_agree_and_use_matching_intervals():
    text = """End of period (in EURm) Q3 28 Q3 27 9M 28 9M 27
Group net Income 30 20 100 70
Interest paid and payable to holders of deeply subordinated notes (3) (2) (8) (5)
and undated subordinated notes, issue premium amortisation
Adjusted ROE Group net income 27 18 92 65
Calculation of Earnings Per Share (EPS)
IAS 33
Average number of shares (thousands) 9M 28 H1 28 2027
Group net income (in EURm) 100 70 120
Interest on deeply subordinated notes and undated subordinated notes (in EURm) (8) (6) (10)
Adjusted Group net income (in EURm) 92 64 110"""
    assert eps_profit(text, 2028, 3) == 137
    for bad in (
        text.replace("110", "120"),
        text.replace("9M 27", "6M 27"),
        text.replace("92 65", "85 65"),
    ):
        assert eps_profit(bad, 2028, 3) is None


def test_opening_reconciles_all_three_columns():
    text = """Tangible net asset value per share
As at As at As at
30.09.28 31.12.27 30.09.27
£m £m £m
Total equity excluding non-controlling interests 110 105 101
Other equity instruments (10) (10) (11)
Goodwill and intangibles (3) (8) (2)
Tangible shareholders' equity attributable to ordinary shareholders of the parent 97 87 88"""
    assert comparative_book(text, "2028-09-30", 97e6, 87e6) == (90e6, 88e6)
    assert comparative_book(text, "2028-09-30", 97e6, 83e6) is None
    assert comparative_book(text.replace("88", "90"), "2028-09-30", 97e6, 87e6) is None
