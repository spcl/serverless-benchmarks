// Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
// Entry point of a SeBS function in the Fission Node.js environment.
// The environment loads this module when specializing a pod for the function,
// which also loads the benchmark.
const handler = require('./handler');

handler.load();

module.exports = async (context) => ({ status: 200, body: await handler.invoke(context.request.body || {}) });
