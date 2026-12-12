<img src="docs/images/banner.png" alt="Xior Housing Bot (Beta): sends you a Telegram message when a room opens up" width="100%">

# Xior Housing Bot (Beta)

Get a Telegram message when a room opens up at a [Xior](https://www.xiorstudenthousing.eu/) student residence.

[![Downloads](https://img.shields.io/github/downloads/koraykarcan/xior-housing-bot/total?label=downloads&color=2f6f4f)](https://github.com/koraykarcan/xior-housing-bot/releases)
[![Release](https://img.shields.io/github/v/release/koraykarcan/xior-housing-bot?label=version&color=555&include_prereleases)](https://github.com/koraykarcan/xior-housing-bot/releases)
[![CI](https://github.com/koraykarcan/xior-housing-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/koraykarcan/xior-housing-bot/actions/workflows/ci.yml)

> [!WARNING]
> **Beta.** Reading rooms after a real sign-in has only been tested against a simulated portal. Keep checking Xior yourself and [report problems](https://github.com/koraykarcan/xior-housing-bot/issues).

- Watches any Xior residence, in any city or country
- Signs in with your own Xior account, through Google Chrome
- Desktop app or command line, for you and your roommates

## Windows

1. Download `xiorbot.exe` from [Releases](https://github.com/koraykarcan/xior-housing-bot/releases) and open it. You also need Google Chrome.
2. Enter your Telegram details and your Xior login ([how to get them](docs/GUIDE.md#telegram-setup)).
3. Add your residences and press **Start Monitoring**.

<img src="docs/images/gui-screenshot.png" alt="The desktop app, with placeholder data" width="100%">

## macOS and Linux

You need Python 3.11 or newer and Google Chrome.

```bash
git clone https://github.com/koraykarcan/xior-housing-bot.git
cd xior-housing-bot
python3 -m venv .venv && source .venv/bin/activate
pip install ".[gui]"
xiorbot init    # asks for your settings
xiorbot run     # or: xiorbot gui
```

## Good to know

- The first run only records what is already listed. You get a message for everything new after that.
- Your settings stay on your computer. The bot never applies or books for you.
- Windows may show a SmartScreen warning because the app is not signed. Checksums are on the release page.
- Settings, running it 24/7 and troubleshooting are in the [guide](docs/GUIDE.md).

Unofficial project, not affiliated with Xior Student Housing or Yardi RentCafe. [GPL-3.0 license](LICENSE).
