# AI Setter Lab

One page (`/lab`) to talk to the same appointment setter on seven voice AI providers (Retell, ElevenLabs, OpenAI Realtime, Ultravox, Vapi, Deepgram, Google Gemini Live), compare them, and watch it book the Google Meet on the calendar during the call.

- Built from the Finance Car call agent lab, for a remodeling appointment-setting client. The client's own script is in `app/default_script.md` and can be edited on the page.
- **Your details** on the page: setter's name, company, closer, lead company and state, time zone, extra notes, the script, and the Calendly link + Personal Access Token. The token is kept on the server only (`data/lab.json`, mode 600) and never sent back to the browser.
- **Calendar:** without a Calendly token the setter books on a sample calendar (weekdays 9-17 in the caller's time zone). With a token it reads open times from the Calendly event and books through Calendly's scheduling API, so Calendly sends the invite and the client's automations run.
- **Tools:** the providers call `/lab/tool/check_availability` and `/lab/tool/book_appointment` on this server (a random word in the address keeps others out). OpenAI's tool calls come from the page to `/lab/api/tool/...`.
- **Keys** only in `.env`. `deploy/setup.sh` copies them from the Finance Car demo on the same server.
- Prices, models and voices: `lab_config.json`. Longest call: 20 minutes.
- Server: `/var/www/setter-demo`, service `setter-demo`, port 8460, `https://setter-demo.greatodeal.tech/lab`. First install `bash deploy/setup.sh`, updates `bash deploy/update.sh`.
- Not tried yet with real keys, a real call or a real Calendly account.
