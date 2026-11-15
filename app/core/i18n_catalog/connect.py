"""Catalog of server texts: the one-time connect pages and link issuers."""
MESSAGES: dict = {
    "connect.err.secretInArgument": {
        "uk": "Схоже, що в аргумент потрапив пароль або ключ. Він відхилений; введіть його лише на сторінці підключення.",
        "en": "The argument looks like a password or a key. It was rejected; type secrets only on the connect page.",
    },
    "connect.title.mail": {
        "uk": "Підключення пошти",
        "en": "Connect a mailbox",
    },
    "connect.title.anthropic_key": {
        "uk": "Ключ Anthropic",
        "en": "Anthropic key",
    },
    "connect.warning.mail": {
        "uk": "Продовжуйте лише якщо ви самі попросили підключити цю пошту.",
        "en": "Only continue if you asked to connect this mailbox.",
    },
    "connect.warning.anthropic_key": {
        "uk": "Продовжуйте лише якщо ви самі попросили задати цей ключ.",
        "en": "Only continue if you asked to set this key.",
    },
    "connect.warning.calendar": {
        "uk": "Продовжуйте лише якщо ви самі попросили підключити цей календар.",
        "en": "Only continue if you asked to connect this calendar.",
    },
    "connect.requestedByMcp": {
        "uk": "Запит від MCP-агента о {time}",
        "en": "Requested by MCP agent at {time}",
    },
    "connect.alreadyConfigured": {
        "uk": "Уже налаштовано; збереження замінить значення.",
        "en": "Already configured; saving replaces it.",
    },
    "connect.label.address": {
        "uk": "Адреса",
        "en": "Address",
    },
    "connect.label.mailSecret": {
        "uk": "Пароль застосунку",
        "en": "App password",
    },
    "connect.label.keySecret": {
        "uk": "Ключ API",
        "en": "API key",
    },
    "connect.submit": {
        "uk": "Зберегти",
        "en": "Save",
    },
    "connect.attemptsLeft": {
        "uk": "Залишилось спроб: {left}.",
        "en": "Attempts left: {left}.",
    },
    "connect.err.rejected": {
        "uk": "Значення не прийнято.",
        "en": "The value was not accepted.",
    },
    "connect.err.unreachable": {
        "uk": "Не вдалося зв'язатися із сервісом. Спробуйте ще раз.",
        "en": "Could not reach the service. Try again.",
    },
    "connect.err.internal": {
        "uk": "Внутрішня помилка. Спробуйте ще раз.",
        "en": "Internal error. Try again.",
    },
    "connect.gone": {
        "uk": "Це посилання вже недійсне. Попросіть у Claude нове.",
        "en": "This link is no longer valid. Ask Claude for a new one.",
    },
    "connect.done.mail": {
        "uk": "Пошту підключено. Знайдені ярлики:",
        "en": "Mailbox connected. Labels found:",
    },
    "connect.done.mailHint": {
        "uk": "Увімкніть ярлики з Claude через mailbox(label_set).",
        "en": "Enable labels from Claude with mailbox(label_set).",
    },
    "connect.done.anthropic_key": {
        "uk": "Ключ збережено.",
        "en": "The key is saved.",
    },
    "connect.title.calendar": {
        "uk": "Підключення календаря",
        "en": "Connect a calendar",
    },
    "connect.label.calendarName": {
        "uk": "Календар",
        "en": "Calendar",
    },
    "connect.label.calendarSecret": {
        "uk": "Секретна адреса ICS (Google: «Секретна адреса у форматі iCal»; Outlook: «Опублікувати календар» → ICS)",
        "en": "Secret ICS address (Google: \"Secret address in iCal format\"; Outlook: \"Publish a calendar\" → ICS)",
    },
    "connect.err.calendarUrl": {
        "uk": "Це не адреса https:// або webcal:// календаря.",
        "en": "This is not an https:// or webcal:// calendar address.",
    },
    "connect.err.calendarHost": {
        "uk": "Підтримуються лише адреси Google Calendar і Outlook.",
        "en": "Only Google Calendar and Outlook addresses are supported.",
    },
    "connect.err.calendarParse": {
        "uk": "За цією адресою не календар ICS.",
        "en": "The address does not return an ICS calendar.",
    },
    "connect.done.calendar": {
        "uk": "Календар підключено. Подій у вікні ±30 днів: {events}, з них з учасниками: {with_attendees}.",
        "en": "Calendar connected. Events within ±30 days: {events}, with attendees: {with_attendees}.",
    },
    "connect.done.close": {
        "uk": "Цю вкладку можна закрити.",
        "en": "You can close this tab.",
    },
}
MESSAGES.update({
    "connect.title.telegram_bot": {
        "uk": "Токен Telegram-бота",
        "en": "Telegram bot token",
    },
    "connect.warning.telegram_bot": {
        "uk": "Продовжуйте лише якщо ви самі створили цього бота в @BotFather і хочете його підключити.",
        "en": "Only continue if you created this bot in @BotFather and want to connect it.",
    },
    "connect.label.botSecret": {
        "uk": "Токен бота",
        "en": "Bot token",
    },
    "connect.done.telegram_bot": {
        "uk": "Бота підключено. Перезапустіть Recall, щоб кнопки в Telegram запрацювали.",
        "en": "Bot connected. Restart Recall so the Telegram buttons start working.",
    },
})
# google-workspace-connect-06: the OAuth client page and Google's callback
MESSAGES.update({
    "connect.title.google": {
        "uk": "Підключення акаунта Google",
        "en": "Connect a Google account",
    },
    "connect.warning.google": {
        "uk": "Продовжуйте лише якщо ви самі попросили підключити цей акаунт Google. Далі відкриється вхід Google.",
        "en": "Only continue if you asked to connect this Google account. Google's sign-in opens next.",
    },
    "connect.label.googleClientId": {
        "uk": "Ідентифікатор клієнта OAuth (…apps.googleusercontent.com)",
        "en": "OAuth client ID (…apps.googleusercontent.com)",
    },
    "connect.label.googleSecret": {
        "uk": "Секрет клієнта",
        "en": "Client secret",
    },
    "connect.err.googleClient": {
        "uk": "Це не ідентифікатор клієнта Google (має закінчуватися на .apps.googleusercontent.com) або секрет порожній.",
        "en": "This is not a Google client ID (it ends with .apps.googleusercontent.com) or the secret is empty.",
    },
    "connect.err.googleRefused": {
        "uk": "Google не дав доступу: {code}.",
        "en": "Google did not grant access: {code}.",
    },
    "connect.err.googleState": {
        "uk": "Ця відповідь Google не належить до входу, який почав Recall, або вже використана. Почніть підключення знову.",
        "en": "This Google reply does not belong to a sign-in Recall started, or it was already used. Start the connection again.",
    },
    "connect.err.googleAuth": {
        "uk": "Не вдалося завершити вхід Google: {code}.",
        "en": "Could not finish the Google sign-in: {code}.",
    },
    "connect.err.googleLabels": {
        "uk": "Акаунт підключено, але ярлики не отримано: {code}. Оновіть їх пізніше на екрані «Пошта».",
        "en": "The account is connected, but its labels were not read: {code}. Refresh them later on the Mail screen.",
    },
    "connect.err.googleCalendar": {
        "uk": "Календар не підключено: календар iCal з такою назвою вже є.",
        "en": "The calendar was not connected: an iCal calendar with this name already exists.",
    },
    "connect.done.google": {
        "uk": "Акаунт {address} підключено, лише читання. Знайдені ярлики:",
        "en": "Account {address} connected, read-only. Labels found:",
    },
    "connect.done.googleHint": {
        "uk": "Календар і INBOX увімкнено, Диск вимкнено: увімкніть його в Налаштуваннях → Google; інші ярлики вмикаються на екрані «Пошта».",
        "en": "Calendar and INBOX on, Drive off: enable it in Settings → Google; other labels are enabled on the Mail screen.",
    },
})
