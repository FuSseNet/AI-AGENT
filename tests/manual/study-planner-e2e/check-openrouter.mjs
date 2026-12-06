const key = process.env.ASSISTANT_API_KEY;
const model = process.env.ASSISTANT_MODEL;

async function checkToolCall() {
  if (!key || !model) {
    throw new Error("Set ASSISTANT_API_KEY and ASSISTANT_MODEL in the local environment.");
  }

  const tool = {
    type: "function",
    function: { name: "report_ready", parameters: { type: "object", properties: {} } },
  };
  const response = await fetch("https://openrouter.ai/api/v1/chat/completions", {
    method: "POST",
    redirect: "error",
    signal: AbortSignal.timeout(60000),
    headers: { Authorization: `Bearer ${key}`, "Content-Type": "application/json" },
    body: JSON.stringify({
      model,
      messages: [{ role: "user", content: "Call the report_ready tool now." }],
      tools: [tool],
      tool_choice: { type: "function", function: { name: tool.function.name } },
      provider: { require_parameters: true },
      max_tokens: 512,
      stream: false,
    }),
  });
  if (!response.ok) {
    throw new Error(`OpenRouter HTTP ${response.status}`);
  }
  const reply = await response.json();
  const calls = reply.choices?.[0]?.message?.tool_calls ?? [];
  if (!calls.some((call) => call.function?.name === tool.function.name)) {
    throw new Error("The model did not return the expected tool call.");
  }
  console.log("PASS: OpenRouter returned a native tool call.");
}

try {
  await checkToolCall();
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
