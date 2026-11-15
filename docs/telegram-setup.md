# Telegram task cards: setup for a non-programmer

Every day Recall can send you a deck of task cards in Telegram: approve a proposed task, mark it done, postpone it. Tapping "Open" shows the cards as a small app inside Telegram. It takes three steps. Open Recall, go to **Settings**, and find the section **Telegram cards**: each step there has a mark that turns green when the step is done. The page tells you which step is next and why the previous one is not finished.

Everything stays on your own computer. Only the bot (a private Telegram chat between you and your bot) and your own phone, over your private Tailscale network, ever talk to Recall. Nothing is opened to the public internet.

If you only finish steps 1 and 3, the cards still come: just inside the chat, as messages with buttons, instead of the small app. Step 2 is what adds the app.

## Step 1. The bot

You need your own Telegram bot. It is free and takes two minutes.

1. In Telegram, search for **@BotFather** (the one with a blue check mark) and open the chat.
2. Send `/newbot`.
3. BotFather asks for a name. Type anything, for example `My Recall`.
4. BotFather asks for a username. It must end in `bot`, for example `my_recall_cards_bot`. If it is taken, try another.
5. BotFather replies with a long token that looks like `123456789:AA...`. Keep this chat open; you will paste the token in a moment. Never send the token to anyone.
6. In Recall, **Settings -> Telegram cards**, press **Open the token page**. A new browser tab opens. Paste the token there and press Save. The page checks the token with Telegram before saving it.
7. In Telegram, open your new bot (BotFather gives you a link like `t.me/my_recall_cards_bot`) and send it `/start`.
8. Back in Recall, press **Find me (after /start)**. You will see your own name. Press **This is me**.

Step 1 turns green when both the token and your chat are saved. Recall then asks you to restart it once ("Restart Recall"): close it and start it again the way you normally do.

If this step fails:
- "Nobody found": you have not sent `/start` to the bot yet, or you sent it to a different bot. Send it and press Find me again.
- The token page says the token is wrong: copy it again from BotFather without spaces. If you lost it, send `/token` to BotFather.
- You see a group chat name: use a private chat with the bot, not a group.

## Step 2. The phone address (Tailscale)

The Telegram app on your phone must be able to reach Recall on your computer. Tailscale does this safely: it links your devices into a private network that only you can join.

On the computer (Windows):
1. Go to `tailscale.com/download`, download the Windows installer and run it.
2. Sign in when asked (a Google or Microsoft account is enough).
3. The Tailscale icon appears near the clock. When it says "Connected", the computer is on your private network.

On the phone:
1. Install **Tailscale** from the App Store or Google Play.
2. Sign in with the **same account** as on the computer.
3. Switch it on. Keep it on whenever you want to use the cards app.

In Recall, **Settings -> Telegram cards -> step 2**:
1. Recall shows the address it found for your computer, in the form `https://pc-name.tailXXXX.ts.net`. Press **Use this**. If it found nothing, type the address you see in the Tailscale window.
2. Recall shows one command. Press **Copy command**, open a terminal (press the Windows key, type `cmd`, press Enter), paste the command and press Enter. This tells Tailscale to share Recall with your phone only.
3. Press **Use this** (or **Save address**) again if the status is still red; Recall now checks that the address answers.

Step 2 turns green when the address answers from this computer.

If this step fails:
- "The address does not answer": the command from the previous sub-step was not run, or Tailscale is turned off. Run it again and check that the Tailscale icon says Connected.
- "This address works only on this PC": you typed `localhost` or an address beginning with `127`; use the `.ts.net` address.
- The command is not found: close and reopen the terminal after installing Tailscale.

## Step 3. The check

When step 2 is green, step 3 shows "Needs action" and a **Send a test deck** button: the address works, but no deck has reached Telegram yet.

1. In **Settings -> Telegram cards -> step 3**, press **Send a test deck**.
2. Open your bot in Telegram. A message arrives with an **Open** button. Tap it: the cards appear inside Telegram.

Step 3 turns green once a deck has been delivered to Telegram; the page refreshes the status by itself a few seconds after you press the button. A test can be sent once per 10 minutes.

An empty deck is not sent: if no tasks are waiting, nothing arrives and step 3 stays as it is. That is fine; it turns green with the first deck Recall delivers, by the test button or by the daily send.

If this step fails:
- "The bot is not set up yet": finish steps 1 and 2 first and restart Recall.
- "Try again later": the 10 minute limit; wait and press again.
- The message arrives but **Open** does nothing or the page does not load: Tailscale is off on the phone, or the command from step 2 was not run. Cards will still work in the chat itself, with buttons under each message.

## Later changes

- To change the bot or the address, go back to **Settings -> Telegram cards**; the same buttons work again.
- Do not use `tailscale funnel` or open a port on your router: that would put Recall on the public internet. The steps above never need it.
