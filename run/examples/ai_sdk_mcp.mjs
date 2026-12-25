// One AUBG game with the Vercel AI SDK, a Chat Completions provider and `aubg mcp`.
//
// Without `pictureToUser` this SDK sends the picture of a tool result as text with such a
// provider. The program first shows the model a test picture over the same path, which uses
// no game, and stops when the model did not see it. See docs/frameworks.md. Node 22.2 or
// later.
//
//   npm install ai @ai-sdk/mcp @ai-sdk/openai-compatible zod
//   AUBG_BASE_URL=... AUBG_API_KEY=... OPENAI_BASE_URL=... OPENAI_API_KEY=... \
//     node ai_sdk_mcp.mjs
import { createMCPClient } from "@ai-sdk/mcp";
import { Experimental_StdioMCPTransport } from "@ai-sdk/mcp/mcp-stdio";
import { createOpenAICompatible } from "@ai-sdk/openai-compatible";
import { generateText, isStepCount, tool } from "ai";
import { crc32, deflateSync } from "node:zlib";
import { z } from "zod";

const NAME = "your-model";
const provider = createOpenAICompatible({
  name: "my-provider",
  baseURL: process.env.OPENAI_BASE_URL,
  apiKey: process.env.OPENAI_API_KEY,
});
const model = provider(NAME);
const NOTE = "The newest picture of a tool:";

// Take the pictures out of the tool results and send the newest one as a user message.
function pictureToUser({ messages }) {
  const isPicture = (part) => part.type === "file" || part.type === "image-data";
  let newest;
  const rest = messages.map((message) => {
    if (message.role !== "tool") return message;
    const content = message.content.map((result) => {
      if (result.output?.type !== "content") return result;
      newest = result.output.value.filter(isPicture).at(-1) ?? newest;
      const value = result.output.value.filter((part) => !isPicture(part));
      return { ...result, output: { type: "content", value } };
    });
    return { ...message, content };
  });
  if (!newest) return {};
  // The SDK keeps what this function returns, so the picture before this one goes out.
  const others = rest.filter((message) => message.content[0]?.text !== NOTE);
  const data = newest.data?.data ?? newest.data;
  const picture = { type: "file", mediaType: newest.mediaType, data };
  const content = [{ type: "text", text: NOTE }, picture];
  return { messages: [...others, { role: "user", content }] };
}

// A PNG of four stripes in random colors, and their names from left to right.
const COLORS = {
  red: [255, 0, 0],
  green: [0, 255, 0],
  blue: [0, 0, 255],
  yellow: [255, 255, 0],
  white: [255, 255, 255],
  black: [0, 0, 0],
};
function testPicture() {
  const left = Object.keys(COLORS);
  const names = [0, 1, 2, 3].map(
    () => left.splice(Math.floor(Math.random() * left.length), 1)[0],
  );
  const row = [0, ...names.flatMap((name) => Array(160).fill(COLORS[name]).flat())];
  const part = (kind, data) => {
    const body = Buffer.concat([Buffer.from(kind), data]);
    const [size, crc] = [Buffer.alloc(4), Buffer.alloc(4)];
    size.writeUInt32BE(data.length);
    crc.writeUInt32BE(crc32(body));
    return Buffer.concat([size, body, crc]);
  };
  const head = Buffer.from([0, 0, 2, 128, 0, 0, 1, 104, 8, 2, 0, 0, 0]); // 640 x 360
  const pixels = deflateSync(Buffer.concat(Array(360).fill(Buffer.from(row))));
  const start = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]);
  const end = part("IEND", Buffer.alloc(0));
  const png = Buffer.concat([start, part("IHDR", head), part("IDAT", pixels), end]);
  return { png, names };
}

const { png, names } = testPicture();
const test_picture = tool({
  description: "Returns a picture of four stripes.",
  inputSchema: z.object({}),
  execute: async () => png.toString("base64"),
  toModelOutput: ({ output }) => ({
    type: "content",
    value: [
      { type: "file", mediaType: "image/png", data: { type: "data", data: output } },
    ],
  }),
});
const check = await generateText({
  model,
  tools: { test_picture },
  prompt: "Call test_picture. Name the colors of its stripes from left to right.",
  stopWhen: isStepCount(5),
  prepareStep: pictureToUser,
});
const colors = new RegExp(`\\b(${Object.keys(COLORS).join("|")})\\b`, "g");
const said = check.text.toLowerCase().match(colors);
if (String(said?.slice(0, 4)) !== String(names)) {
  console.error(`your model did not see the picture: ${names}. It said: ${check.text}`);
  process.exit(1);
}

const client = await createMCPClient({
  transport: new Experimental_StdioMCPTransport({
    command: "aubg",
    args: ["mcp"],
    env: process.env,
  }),
  protocolVersionDiscovery: false, // else a slow first start of `aubg mcp` is an error
});
const game = await generateText({
  model,
  tools: await client.tools(),
  prompt:
    "Play one AUBG match to its end. Start it with exactly these names: " +
    `model ${NAME}, harness my-agent.`,
  stopWhen: isStepCount(100000), // the default ends the run after one step
  prepareStep: pictureToUser,
});
console.log(game.text);
await client.close();
