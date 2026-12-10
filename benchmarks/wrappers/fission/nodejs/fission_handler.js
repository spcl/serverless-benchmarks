// Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
// Entry point of a SeBS function in the Fission Node.js environment.
// The environment loads this module when specializing a pod for the function,
// which also loads the benchmark.
const handler = require('./handler');

handler.load();

// SeBS probes the function after an update; a probe must not run the benchmark.
module.exports = async (context) => context.request.headers['x-sebs-probe']
  ? { status: 200, body: require('os').hostname() }
  : { status: 200, body: await handler.invoke(context.request.body || {}) };
