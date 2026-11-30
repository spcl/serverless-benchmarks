// Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.

// The benchmark must define Benchmark.Function with JsonObject Handler(JsonObject input).

using System;
using System.Globalization;
using System.IO;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Nodes;
using Amazon.Lambda.Core;
#if NATIVE_AOT
using System.Threading.Tasks;
using Amazon.Lambda.RuntimeSupport;
#endif

namespace ServerlessBench;

public class Handler
{
    private const string ColdStartMarker = "/tmp/cold_run";
    private static readonly object ColdStartLock = new();
    // Cached so that the ID stays the same even if the marker cannot be read or written
    private static string? cachedContainerId;

    // Skip HTML-safe escaping, matching the other wrappers' output.
    private static readonly JsonSerializerOptions JsonOptions =
        new() { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping };

#if NATIVE_AOT
    // The native-aot variant is a custom runtime, which has to poll Lambda for invocations itself
    public static async Task Main()
    {
        Func<Stream, ILambdaContext, Stream> handler = new Handler().HandleRequest;
        await LambdaBootstrapBuilder.Create(handler).Build().RunAsync();
    }
#endif

    public Stream HandleRequest(Stream input, ILambdaContext context)
    {
        // Before the benchmark, so that the first of concurrent invocations is the cold one
        (bool isCold, string containerId) = CheckColdStart();
        JsonObject evt = ParseEvent(input);

        DateTimeOffset begin = DateTimeOffset.UtcNow;
        JsonObject result = new Benchmark.Function().Handler(evt);
        DateTimeOffset end = DateTimeOffset.UtcNow;

        var body = new JsonObject
        {
            ["begin"] = FormatTimestamp(begin),
            ["end"] = FormatTimestamp(end),
            ["results_time"] = 0,
            ["is_cold"] = isCold,
            ["result"] = result,
            ["request_id"] = context.AwsRequestId,
            ["cold_start_var"] = Environment.GetEnvironmentVariable("cold_start") ?? "",
            ["container_id"] = containerId,
        };
        var response = new JsonObject
        {
            ["statusCode"] = 200,
            ["body"] = body.ToJsonString(JsonOptions),
        };
        return new MemoryStream(Encoding.UTF8.GetBytes(response.ToJsonString(JsonOptions)));
    }

    // HTTP triggers wrap the input in a JSON string under "body".
    private static JsonObject ParseEvent(Stream input)
    {
        JsonObject evt = JsonNode.Parse(input) as JsonObject ?? new JsonObject();
        if (evt["body"] is JsonValue body && body.TryGetValue(out string? text)
            && JsonNode.Parse(text) is JsonObject parsed)
        {
            return parsed;
        }
        return evt;
    }

    // Locked because Lambda can run concurrent invocations in one process
    private static (bool, string) CheckColdStart()
    {
        lock (ColdStartLock)
        {
            if (cachedContainerId != null)
            {
                return (false, cachedContainerId);
            }
            if (File.Exists(ColdStartMarker))
            {
                try
                {
                    cachedContainerId = File.ReadAllText(ColdStartMarker);
                }
                catch (Exception e) when (e is IOException or UnauthorizedAccessException)
                {
                    cachedContainerId = NewContainerId();
                }
                return (false, cachedContainerId);
            }
            cachedContainerId = NewContainerId();
            try
            {
                File.WriteAllText(ColdStartMarker, cachedContainerId);
            }
            catch (Exception e) when (e is IOException or UnauthorizedAccessException)
            {
                // Best effort: without the marker, a new process here also reports a cold start
            }
            return (true, cachedContainerId);
        }
    }

    private static string NewContainerId() => Guid.NewGuid().ToString("N").Substring(0, 8);

    // seconds.microseconds, like the other wrappers.
    private static string FormatTimestamp(DateTimeOffset ts)
    {
        long micros = (ts.UtcTicks - DateTimeOffset.UnixEpoch.UtcTicks) / 10;
        return string.Format(
            CultureInfo.InvariantCulture, "{0}.{1:D6}", micros / 1_000_000, micros % 1_000_000);
    }
}
