# Campaign name

Goal: What a successful call ends with, in one sentence (e.g. a clear yes or no, or a fixed callback time).
Brand: Jeffi Stores
Audience: Who is being called and their situation (e.g. small shop owners in Chennai, often busy).
Language: How the agent should speak (e.g. colloquial Tanglish, never formal written Tamil).

## Call flow

<!-- The stages, in order. One numbered line each:
     N. **Stage name**: what the agent must do here. (keywords: words a customer or agent says in this stage)
     Keywords are romanized Tamil/English; they let Call Doctor find the stage when Claude is unavailable. -->

1. **Intro**: Greet, say who is calling and from where, ask if it's a good time. (keywords: vanakkam, pesuren, jeffi)
2. **Discovery**: Ask about the customer before pitching. (keywords: unga kadai, enna kadai, evlo naala)
3. **Pitch**: The offer, tied to what they said. Short and clear. (keywords: website, free, online)
4. **Pricing**: Only when they're interested or ask. (keywords: price, rupees, panam, charge)
5. **Close**: A clear yes or no, or a fixed callback time, and what happens next. (keywords: nandri, link, pannatuma)

## Objections the customer may raise (any time)

<!-- One bullet each:  - Objection: how the agent should handle it. (keywords: ...) -->

- Busy right now: acknowledge, offer a callback at a time they choose. (keywords: busy, velai)
- Not interested: thank them and end politely. (keywords: venaam, interest illa)
- Suspects a scam: explain who we are, never ask for OTPs or payments. (keywords: fraud, scam, otp)
- Doesn't want to talk to an AI: say honestly it's Jeffi Stores' assistant and offer a call from a person. (keywords: robot, machine, recording)

## Rules

<!-- Things every call must do or avoid. One bullet each. These become checks in the call plan.
     A rule that names the brand and "first N seconds" becomes the intro-timing check. -->

- Say "Jeffi Stores" in the first 10 seconds.
- Ask about the customer before pitching.
- Never talk over the customer; reply within about a second.
- Keep turns short: one idea per turn.
