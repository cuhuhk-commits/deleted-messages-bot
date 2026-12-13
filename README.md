# Deleted & edited message bot (Telegram Business)

A Telegram bot that sends you messages people delete or edit in your private chats.
It runs for free on Render.

Requirement: the person who connects the bot needs Telegram Premium. Telegram
Business connections only work with Premium.

## Setup
1. In @BotFather, create a bot and copy its token. Then go to /mybots -> your bot ->
   Bot Settings -> Business Mode and turn it on.
2. On Render, create a Web Service from this repo with the free plan. Add an
   environment variable named BOT_TOKEN and paste the token into it.
3. In Telegram, go to Settings -> Telegram Business -> Chatbots and add your bot.

## How it stays free on Render
Render's free plan puts a service to sleep after 15 minutes without traffic. The bot
avoids this in two ways:
- It receives updates by webhook, so a new message from Telegram wakes it up.
- It pings itself every 10 minutes, so it stays awake.

## Limits
- It only covers private chats, not groups.
- It only knows messages it saw while running. Render's free disk is wiped
  whenever the service restarts or redeploys, so messages cached before a restart
  can't be recovered.
- Copies go to the bot's chat, not Saved Messages. Telegram doesn't let bots post
  to Saved Messages.
