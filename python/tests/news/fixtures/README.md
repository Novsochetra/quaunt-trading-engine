# Engine 02 recorded fixtures - provenance

All files were downloaded from the real sources on **2026-12-11 between 10:00:00Z and 10:00:16Z**
(UTC) from the development environment with `curl -A "quantlab-news-collector/0.1" -L`.
Nothing was invented or edited inside an item. To keep fixtures small, some feeds were
**trimmed to a subset of whole `<item>`/`<entry>` elements**: the bytes before the first item and
after the last item are unchanged, and every kept item is byte-identical to the original
(zero-based item indexes of the original document listed below).

| File | Source URL | Kept items |
|---|---|---|
| `fed_press_monetary.xml` | https://www.federalreserve.gov/feeds/press_monetary.xml | all 15 |
| `fed_press_all.xml` | https://www.federalreserve.gov/feeds/press_all.xml | 0,1,2,11,14 of 20 |
| `sec_press.rss` | https://www.sec.gov/news/pressreleases.rss | 0,1,12 of 25 |
| `ecb_press.xml` | https://www.ecb.europa.eu/rss/press.html | all 15 |
| `boe.xml` | https://www.bankofengland.co.uk/rss/news | 0,1,2 of 50 |
| `bea.xml` | https://apps.bea.gov/rss/rss.xml | 0,1,2 of 51 |
| `bitcoincore.xml` | https://bitcoincore.org/en/rss.xml | 0,1,2 of 125 |
| `bitcoinops.xml` (Atom) | https://bitcoinops.org/feed.xml | entries 0,2 of 10 |
| `cointelegraph.xml` | https://cointelegraph.com/rss | 0,6,13,19,29 of 30 |
| `theblock.xml` | https://www.theblock.co/rss.xml | 2,3,4,6,9,17 of 20 |
| `bitcoinmagazine.xml` | https://bitcoinmagazine.com/feed | 3,5 of 10 |
| `newsbtc.xml` | https://www.newsbtc.com/feed/ | 1,4 of 10 |
| `fed_fomccalendars.htm` | https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm | full page |
| `ecb_mgcgc_calendar.htm` | https://www.ecb.europa.eu/press/calendars/mgcgc/html/index.en.html | full page |
| `bea_schedule.htm` | https://www.bea.gov/news/schedule | full page |

Trimming was done with a byte-level script that slices whole elements (regex
`<item\b.*?</item>` / `<entry\b.*?</entry>`); each trimmed file was re-parsed with an XML
parser to confirm it is well-formed.

Synthetic data (e.g. hypothetical retraction/denial headlines, entity-expansion XML) is never
stored here: it is generated inside the tests and named `synthetic`.
