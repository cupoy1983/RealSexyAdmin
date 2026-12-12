declare module "@novnc/novnc" {
  export default class RFB extends EventTarget {
    constructor(target: HTMLElement, urlOrChannel: string, options: { wsProtocols: string[] });
    scaleViewport: boolean;
    disconnect(): void;
  }
}
