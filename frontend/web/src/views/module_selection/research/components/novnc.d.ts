declare module "@novnc/novnc" {
  export default class RFB extends EventTarget {
    constructor(target: HTMLElement, urlOrChannel: string, options: { wsProtocols: string[] });
    scaleViewport: boolean;
    sendKey(keysym: number, code: string, down?: boolean): void;
    disconnect(): void;
  }
}
