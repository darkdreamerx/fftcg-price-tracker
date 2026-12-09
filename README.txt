FF TCG PRICE TRACKER
====================

Tracks prices for Final Fantasy TCG (Square Enix) singles and sealed products,
keeps a daily price history, values your collection, and alerts you when
something drops to your target price.

HOW TO START
------------
1. Unzip this folder anywhere (Desktop or Documents is fine).
2. Double-click the launcher for your computer:
     Windows:  Start (Windows).bat
     Mac:      Start (Mac).command
3. The app opens in your web browser. Leave the small black window open
   while you use it. Close that window to stop the app.

The first start downloads every set, which takes a minute or two.

FIRST TIME ONLY
---------------
* Needs Python 3.8 or newer (free). If it's missing, the launcher opens the
  download page for you. On Windows, tick "Add python.exe to PATH" during
  install.
* Mac: if macOS says the file "can't be opened because it is from an
  unidentified developer", right-click (or Control-click) the file, choose
  Open, then Open again. You only need to do this once.
* Windows: if a blue "Windows protected your PC" box appears, click
  "More info", then "Run anyway".

WHAT IT DOES
------------
* Browse: search every card and sealed product, filter by set, rarity,
  element, type, finish (Normal/Foil) and price, and sort by any column,
  including 7 and 30 day price change. Click a row for the price chart and
  links to TCGplayer and eBay (sold and current listings).
* My collection: add what you own (with what you paid, optional) to see its
  total market value and gain or loss. Export to CSV for Excel.
* Shops: prices from independent online card shops, checked once a day and
  shown next to the TCGplayer price ("Best shop" column and on each card).
  About 50 sellers are included to start: Cardmarket (Europe's main card
  marketplace, covering thousands of sellers) plus shops in the US, Canada,
  the UK, France, Spain, the UAE, Australia, New Zealand, Singapore, Hong
  Kong, Taiwan and Japan. Shops where nothing can be read are hidden.
* Live web search (optional): a "Search the web" button on every card finds
  shops that aren't on the list, on any website platform, and reads their
  prices. It needs a Brave Search API key (brave.com/search/api, the free
  monthly credit covers about 1,000 searches). Paste it in the Shops tab.
  From the results you can add any shop to your daily list in one click. Paste any shop's web address in the
  Shops tab to add it. Works with Shopify and WooCommerce shops, which covers
  most small card shops. Other currencies are converted to USD.
* Scraping service (optional): when a shop blocks the app or answers "too
  many requests", the app can fetch that page through ScraperAPI instead
  (scraperapi.com, free plan: 1,000 pages a month). Paste the key in the
  Shops tab and set a monthly limit so it never goes over.
* Watch list: set a target price and get a desktop notification when the
  market price reaches it.

WHERE PRICES COME FROM
----------------------
Shop prices come straight from each shop's website.
TCGplayer prices, via tcgcsv.com, which publishes them once a day. While the
app is open it checks for new prices every 6 hours, and every time you start
it. Each day's prices are saved, so history and the 7/30 day change columns
fill in the more days you run it.

Your data (price history, collection, watch list, shops) lives in a folder
called "FFTCG Price Tracker Data" in your home folder, not in the app folder.
So to update the app you can simply replace the app folder: your data stays.
The first time you run this version it copies your data over from an older
copy of the app automatically. To move to another computer, copy that data
folder too.

If the launcher doesn't work, open a terminal in this folder and run:
    python3 app.py     (Mac)
    py app.py          (Windows)
