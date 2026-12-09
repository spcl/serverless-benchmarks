// Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
// HTTP server running a SeBS function in a Knative service.
const http = require('http'), handler = require('./handler');

// Load the benchmark before listening, so that initialization
// happens before Knative marks the container as ready.
handler.load();

// The function handles one request at a time, as in the Python server.
let last = Promise.resolve();
// Node.js ignores SIGTERM as PID 1, and the pod would stay until its grace period ends.
process.on('SIGTERM', () => last.then(() => process.exit(0)));

http.createServer((req, res) => {
  const chunks = [], arrival = Date.now() / 1000;
  req.on('data', (chunk) => chunks.push(chunk));
  req.on('end', async () => {
    let status = 200, body;
    try {
      const event = JSON.parse(Buffer.concat(chunks).toString() || '{}');
      const run = last.then(() => handler.invoke(event, undefined, arrival));
      last = run.catch(() => {});
      body = await run;
    } catch (e) {
      console.error(e);
      status = 500;
      body = { result: `Error - invocation failed! Reason: ${e}` };
    }
    res.writeHead(status, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify(body));
  });
}).listen(parseInt(process.env.PORT || '8080', 10));
