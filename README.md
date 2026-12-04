# CopyDeck

I trade on several MetaTrader 5 accounts and got tired of juggling a pile of
terminal windows, so I built this. CopyDeck puts your MT5 terminals side by
side in one window and can copy trades from one account to the others.

It's free, it runs entirely on your own PC, and your passwords stay there.

## What it does

- Runs real MT5 terminals (charts, menus, EAs and all) inside one window.
  Show 1, 2, 4 or 6 at a time and drag the dividers to resize them.
- Copies trades between accounts: opens, closes, partial closes, SL/TP changes
  and pending orders. Lot size can follow a multiplier, the balance ratio, or
  a fixed lot.
- Sends one order to several accounts at once and closes positions in bulk.
- Keeps each terminal's Expert Advisors separate, or shares one EA folder
  between terminals if you prefer.

## Getting started

You need Windows and MetaTrader 5 installed (your broker's own installer is
best).

1. Run `CopyDeck.exe`.
2. Click **Terminal ekle** to open a terminal. Enter your login, or leave it
   blank and log in from inside the terminal as you normally would.
3. To copy trades, open the **Kopyalama** tab and pick a source and a target
   account.

A few things worth knowing: copying only works while CopyDeck is open, trades
opened before you set up a link are left alone, and the interface is in
Turkish for now.

## Building from source

```
pip install -r requirements.txt
python run.py                 # run the app
python run.py --sim           # try it with simulated accounts
python -m unittest tests.test_copier
powershell -File build.ps1    # builds dist\CopyDeck.exe
```

## A word of caution

Trading is risky, and a copier adds its own ways to lose money: delays, a
dropped connection, a broker rejecting an order. Try it on demo accounts
first. The software comes with no warranty and you use it at your own risk.

CopyDeck is an independent project and is not affiliated with MetaQuotes Ltd.
MetaTrader is their trademark, and the terminal itself is not included here.

## License

[MIT](LICENSE)
