# OpenGateway workspace preview

Explore the sample EchoHello production workspace. The preview shows gateway activity, routing, request logs, providers, masked API keys and settings. It uses bundled sample data and runs independently of the gateway.

## Run locally

Run this command from the repository root with Python 3.

```bash
python3 -m http.server 4173 --bind 127.0.0.1 --directory workspace
```

Open [Overview](http://127.0.0.1:4173/#overview) in your browser. The preview follows your system's light or dark appearance.

## Explore the workspace

![Light mode workspace tour showing Overview, Routing, Providers, API keys and Settings](../docs/assets/workspace/navigation.gif)

Start on **Overview** to see request volume and provider health. Open **Routing** to see the primary and fallback providers for Support summaries. The navigation rail also links to **Providers**, **API keys** and **Settings**.

## Trace a fallback

![Dark mode request log filtered to Support summaries, followed by a trace with OpenAI returning 429 and Google returning 200](../docs/assets/workspace/request-fallback.gif)

1. Open **Request logs** and select **Support summaries** from the **Route** filter.
2. Open request `req_7f3a09`. The trace shows an OpenAI rate limit (429) followed by a successful Google response (200).
3. Choose **View route** in the inspector to see the rule that selected the fallback.

[OpenGateway README](../README.md) · [Workspace checks](../CONTRIBUTING.md#workspace-checks)
