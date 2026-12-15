# The web page

Open `http://localhost:8090`, or the address you set in `UI_BIND`. The page refreshes itself and only reads what the agent has already saved, so it does not slow a run down.

## Run

Totals at the top. After an update, they are followed by a short summary of what changed in the documentation. Then every step with its time and tokens. Blue is what the model read, orange is what it wrote. Click a step to open it on the right. While a run is active, a **Right now** box shows the current piece of work and what is still waiting.

![A finished run with its steps on the left and one step on the right](images/web-run.png)

## Input and output of the model

Every step that uses the model lists its calls, with the model that answered. Each call has three parts you can open:

- **Input:** the instructions and the full prompt.
- **Output:** the exact response.
- **Output, easy to read:** the same response, laid out for people.

![The prompt the analyst received for one route](images/web-input.png)

For the writer, the readable form shows the code change it was given, and each paragraph before and after.

![The code change and the paragraphs the writer changed because of it](images/web-writer.png)

## What the judge decided

Disputed sentences come first. A sentence that passed the quick check shows the line that proves it. If the quick check had a doubt, you also see the doubt, the reason of the full check and its quote.

![One disputed and several confirmed sentences](images/web-judge.png)

## All runs

Why each run started, its status and which commit it documented. Open a run to see what it did, or why it failed.

![The table of all runs](images/web-all-runs.png)

## Compare

Time, tokens and text of two runs. Open a line under **What the model wrote** to see the difference in the text.

![Two runs side by side](images/web-compare.png)
