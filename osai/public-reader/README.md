# OSAI Defense Rocket.Chat public reader

Rocket.Chat 8.9 serves channel history to visitors with anonymous reading enabled. Its thread API and protected file downloads require an account. This companion serves public top-level channels, their visible messages and threads, and downloads backed by visible messages. Links to the native app open the same channel for interactive chat. Message content displays as escaped plain text.

Build from this directory. The container listens on port 3100. Proxy only `/public` and `/public/` to it. Mount Rocket.Chat's FileSystem upload volume at `/uploads` read-only under a UID able to read it. Keep native upload protection and room membership checks enabled.

Set `OSAI_ROCKET_URL`, `OSAI_CHAT_URL` (Mattermost), `OSAI_WWW_URL`, and `OSAI_FORUM_URL` to the environment's HTTPS origins. Inject `OSAI_READER_MONGO_URL` through the deployment's secret env file. The Mongo URL must select the Rocket.Chat database. Grant only the `find` action on `rocketchat_room`, `rocketchat_message`, `rocketchat_uploads`, `rocketchat_team` and `rocketchat_settings`.

The reader checks the workspace anonymous-read setting, room type, public team membership policy, and message visibility on each request. Thread replies and file ownership are constrained by room and parent message. File requests recheck that relationship after opening the file and before sending a response. The reader has no write routes.
