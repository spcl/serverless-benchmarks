// Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
// Entry point of a SeBS function in the Nuclio Node.js runtime.
// The runtime loads this module when the processor starts a worker,
// which also loads the benchmark.
const handler = require('./handler');

handler.load();

exports.main = (context, event) => {
  handler.invoke(JSON.parse(event.body.toString() || '{}'), event.id)
    .then((result) => context.callback(result))
    .catch((e) => context.callback([500, `Error - invocation failed! Reason: ${e}`]));
};
