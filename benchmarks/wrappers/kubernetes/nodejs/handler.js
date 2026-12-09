// Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
// Platform-independent part of the Node.js wrapper on Kubernetes platforms.
// Reports the same stage timestamps (epoch seconds) as the Python wrapper.
const WRAPPER_LOAD = Date.now() / 1000;

const crypto = require('crypto'), fs = require('fs'), os = require('os');

const CONTAINER_ID = crypto.randomUUID().slice(0, 8);

// Start of PID 1 in the container; /proc/uptime has a resolution of 10 ms.
function containerStart() {
  try {
    const ticks = parseInt(fs.readFileSync('/proc/1/stat', 'utf8').split(') ').pop().split(' ')[19], 10);
    const boot = Date.now() / 1000 - parseFloat(fs.readFileSync('/proc/uptime', 'utf8'));
    return boot + ticks / 100;
  } catch (e) {
    return null;
  }
}
const CONTAINER_START = containerStart();

let func = null, importTime = [null, null], cold = true;

// Import the benchmark once; runtimes call it during initialization.
function load() {
  if (func === null) {
    const begin = Date.now() / 1000;
    func = require('./function/function.js');
    importTime = [begin, Date.now() / 1000];
  }
}

// requestBegin is the arrival time if the request waited in a queue.
async function invoke(event, requestId, requestBegin = Date.now() / 1000) {
  // Only the first request in the process is cold.
  const isCold = cold;
  cold = false;
  load();
  const begin = Date.now() / 1000;
  const start = process.hrtime();
  const ret = await func.handler(event);
  const elapsed = process.hrtime(start);
  const end = Date.now() / 1000;
  return {
    begin: begin,
    end: end,
    compute_time: elapsed[1] / 1e3 + elapsed[0] * 1e6,
    results_time: 0,
    result: ret,
    request_id: requestId || crypto.randomUUID(),
    is_cold: isCold,
    container_id: CONTAINER_ID,
    hostname: os.hostname(),
    timestamps: {
      container_start: CONTAINER_START,
      wrapper_load: WRAPPER_LOAD,
      import_begin: importTime[0],
      import_end: importTime[1],
      request_begin: requestBegin,
    },
  };
}

module.exports = { load, invoke };
