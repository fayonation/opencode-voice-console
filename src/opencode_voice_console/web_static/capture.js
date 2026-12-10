class LokiCapture extends AudioWorkletProcessor {
  process(inputs) {
    const mono = inputs[0]?.[0];
    if (mono) this.port.postMessage(new Float32Array(mono));
    return true;
  }
}
registerProcessor('loki-capture', LokiCapture);
