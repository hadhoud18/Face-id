# Interview AI: setup guide

Interview AI is a new app on the Face ID home screen. It listens to the interview, spots the interviewer's questions, and shows an answer you can say right away. The answer comes in three lengths, with key points.

```
Browser (index.html)  ──POST /answer, /transcribe──▶  Cloudflare Worker (holds GEMINI_API_KEY)  ──▶  Google Gemini
     speech → text                                     checks origin + access code
```

The AI key is stored only as a secret on the worker. It never appears in `index.html` or on GitHub.

---

## 1. Get a free Gemini API key
1. Open https://aistudio.google.com/apikey and sign in.
2. Click **Create API key** and copy it.

## 2. Create the worker (free Cloudflare account)
1. Go to https://dash.cloudflare.com, then **Workers & Pages › Create › Create Worker**.
2. Name it `interview-ai` and click **Deploy**.
3. Click **Edit code**, delete the sample, paste the whole file `interview-worker.js`, then click **Deploy**.
4. Your address appears at the top, for example `https://interview-ai.<your-subdomain>.workers.dev`.

## 3. Add the secrets
Go to the worker's **Settings › Variables and Secrets › Add**:

| Name | Type | Value |
|---|---|---|
| `GEMINI_API_KEY` | Secret | the key from step 1 |
| `ACCESS_CODE` | Secret | any passphrase you choose, e.g. `ottawa-firmware-2027` |
| `ALLOWED_ORIGINS` | Text | `https://hadhoud18.github.io` |
| `GEMINI_MODEL` | Text (optional) | `gemini-2.5-flash`, which is the default |

Click **Deploy** again after adding them.

## 4. Connect the app
1. Open the Face ID app, unlock, and tap **Interview AI**.
2. Under **AI BACKEND**, paste the worker address and type your access code.
3. Tap **Test connection**. You should see "✅ Connected".

## 5. Check your profile
**MY PROFILE** holds the only facts the AI will use about you. Edit it, fill in the `[fill in]` lines, and tap **Save profile**. If a fact is missing, the AI leaves a placeholder like `[your notice period]` and never makes something up.

---

## Audio from Zoom, Teams and Google Meet

A web page **cannot** read another app's sound directly. Pick one of these under **Audio input**:

| Option | Works with | How |
|---|---|---|
| **Microphone · browser speech** (free, fastest) | Chrome, Edge, Safari | The mic only hears the interviewer through your **speakers**. Don't wear headphones, and turn the volume up. It hears your voice too, but the AI ignores text that isn't a question. |
| **Meeting tab audio** (cleanest) | Google Meet, or Zoom / Teams **in the browser**, using Chrome or Edge on a computer | Press START, choose the meeting **tab**, and switch on **"Share tab audio"**. Only the interviewer's voice is captured, then transcribed by your worker. |
| **Microphone / virtual cable · cloud** | Zoom / Teams **desktop apps**, any browser (incl. Firefox) | Install a virtual cable: **VB-CABLE** (Windows) or **BlackHole** (Mac). In Zoom/Teams set the speaker to the cable, and on Mac use a Multi-Output Device so you still hear it. Then pick the cable as the **Input device** here. |

**Second-monitor setup:** put the meeting on one screen and the Face ID page in a browser window on the other. Use the **Answer text size** slider to make the text easy to read from a distance.

## Buttons
- **START / Pause / Resume / STOP LISTENING**: the dot turns red while live, and the bar shows the audio level.
- **Short / Standard / Detailed**: switch instantly. All three lengths come back together.
- **Show Another Answer · Simplify · More Technical Detail**: regenerate the current answer.
- **Answer what was just said**: forces an answer if auto-detection missed a question.
- **Type or paste a question**: handy for practice, or if the audio fails.

## Troubleshooting
| Message | Fix |
|---|---|
| Cannot reach it | Check the worker address, and that `ALLOWED_ORIGINS` exactly matches the site (no trailing `/`). |
| Wrong access code | The code in the app must match the `ACCESS_CODE` secret. |
| Microphone permission was denied | Click the address-bar padlock › Microphone › Allow. On iPhone: Settings › Safari › Microphone. |
| Speech recognition keeps stopping | Switch Audio input to cloud transcription. |
| Model not found | Set `GEMINI_MODEL` to a current Flash model listed in Google AI Studio. |

**Cost and privacy:** Gemini's free tier covers practice and interviews. On the free tier, Google may use what you send to improve its models. That includes the questions, your profile and any audio clips. Turn on billing in AI Studio if you don't want that.
