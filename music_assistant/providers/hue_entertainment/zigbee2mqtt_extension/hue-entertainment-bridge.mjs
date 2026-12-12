/**
 * Zigbee2MQTT external extension: Hue Entertainment bridge for Music Assistant.
 *
 * Exposes a minimal Ziggurat v2 compatible websocket server so that the
 * `hue-entertainment` Python library (used by Music Assistant's "Hue Lights Sync"
 * plugin) can stream Hue Entertainment frames to Philips Hue lights paired with
 * Zigbee2MQTT, exactly like it does with ZHA + Ziggurat.
 *
 * Supported subset of the protocol:
 *   - Hello notification on connect (protocol version 2)
 *   - SendUnicast request (0x30) -> response + SendConfirm / ApsAckConfirm
 *   - ReceivedAps notifications for frames received from Hue lights
 *   - DeviceJoined notifications on device announce
 *
 * Safety: only unicasts to endpoint 11 of Philips/Signify devices are accepted,
 * nothing else (no ZDO, no broadcast, no other device) can be sent.
 *
 * Also serves GET /devices (JSON) on the same port: the Hue lights with the
 * entertainment cluster (0xFC01 on endpoint 11), with their current nwk address.
 *
 * Install: copy this file to <z2m data>/external_extensions/ (or upload it from the
 * frontend: Settings > Dev console / External extensions), then restart Zigbee2MQTT.
 */

import http from "node:http";
import { createRequire } from "node:module";
import net from "node:net";

// ---- configuration --------------------------------------------------------
const PORT = 9999;
// Address to listen on: "0.0.0.0" for every interface, or one of this machine's addresses.
const HOST = "0.0.0.0";
// Who may connect: IP addresses and/or subnets, e.g. ["192.168.1.50"] (Music Assistant only)
// or ["192.168.1.0/24"]. Empty = any host that can reach the port (a warning is logged).
// Other hosts are disconnected before anything they send is read.
const ALLOWED_CLIENTS = [];
// --------------------------------------------------------------------------

// Limits per connection. hue-entertainment sends one frame at a time and waits for its
// confirm, at most ~25 frames/s (a few more while it reads the lamps): these never bind it,
// but stop a client from flooding the Zigbee network or piling up pending sends.
const MAX_CLIENTS = 2;
const MAX_IN_FLIGHT = 16;
const RATE_PER_S = 100;
const RATE_BURST = 100;

const PROTOCOL_VERSION = 2;
const FRAME_REQUEST = 0;
const FRAME_RESPONSE = 1;
const FRAME_NOTIFICATION = 3;
const CMD_SEND_UNICAST = 0x30;
const NTF_HELLO = 0x00;
const NTF_RECEIVED_APS = 0x10;
const NTF_SEND_CONFIRM = 0x11;
const NTF_APS_ACK_CONFIRM = 0x12;
const NTF_DEVICE_JOINED = 0x20;

const STATUS_OK = 0x00;
const STATUS_MALFORMED = 0x01;
const STATUS_UNKNOWN_COMMAND = 0x02;
const STATUS_INVALID_REQUEST = 0x03;
const STATUS_NOT_STARTED = 0x11;
const STATUS_PAYLOAD_TOO_LONG = 0x22;

const SEND_SUCCESS = 0;
const SEND_FAILED = 0xe9; // MAC no ack, used as generic failure
const SEND_TIMEOUT = 0xa7; // NWK no route / timeout

const FLAG_APS_ACK = 0x02;
const HUE_ENDPOINT = 11;
const ENTERTAINMENT_CLUSTER = 0xfc01;
const PROFILE_HA = 0x0104;
const SEND_UNICAST_HEADER = 23; // <BH8sHHBBBBbBH
const MAX_ASDU = 100;
// Largest valid frame: 3-byte header + SendUnicast header + MAX_ASDU. Anything bigger is refused.
const MAX_FRAME = 3 + 23 + MAX_ASDU;
const SEND_THROTTLED = SEND_FAILED; // over a limit: confirmed as not sent, nothing goes on air
const CONFIRM_TIMEOUT_MS = 5000;

// Z-Stack ZNP constants
const ZNP_AREQ = 2;
const ZNP_AF = 4;
const AF_ACK_REQUEST = 0x10;

const HUE_MANUFACTURERS = ["signify", "philips"];

function header(command, frameType, rid) {
    const buf = Buffer.alloc(3);
    buf.writeUInt8(command, 0);
    buf.writeUInt16LE(((rid << 2) | frameType) & 0xffff, 1);
    return buf;
}

/** Return a net.BlockList holding the allowed addresses and subnets, or undefined for "any". */
function buildAllowList(entries) {
    if (!entries.length) return undefined;
    const list = new net.BlockList();
    for (const entry of entries) {
        const [address, prefix] = String(entry).trim().split("/");
        const family = net.isIPv4(address) ? "ipv4" : net.isIPv6(address) ? "ipv6" : undefined;
        const bits = prefix === undefined ? undefined : Number(prefix);
        const maxBits = family === "ipv4" ? 32 : 128;
        if (!family || (bits !== undefined && !(Number.isInteger(bits) && bits >= 0 && bits <= maxBits))) {
            throw new Error(`[hue-entertainment] invalid ALLOWED_CLIENTS entry: ${entry}`);
        }
        if (bits === undefined) list.addAddress(address, family);
        else list.addSubnet(address, bits, family);
    }
    return list;
}

export default class HueEntertainmentBridge {
    constructor(zigbee, mqtt, state, publishEntityState, eventBus, enableDisableExtension, restartCallback, addExtension, settings, logger) {
        this.zigbee = zigbee;
        this.eventBus = eventBus;
        this.logger = logger;
        this.clients = new Set();
        this.allowList = undefined; // net.BlockList of allowed clients; undefined = any
        this.server = undefined;
        this.wss = undefined;
        this.transId = 0;
        this.onZclPayload = this.onZclPayload.bind(this);
        this.onAnnounce = this.onAnnounce.bind(this);
    }

    get controller() {
        return this.zigbee.zhController;
    }

    get adapter() {
        return this.controller?.adapter;
    }

    log(level, msg) {
        this.logger[level](`[hue-entertainment] ${msg}`);
    }

    async start() {
        const require = createRequire(import.meta.url);
        let WebSocketServer;
        try {
            ({ WebSocketServer } = require("ws"));
        } catch {
            // data dir outside the install dir: resolve from the z2m install
            ({ WebSocketServer } = createRequire(`${process.cwd()}/`)("ws"));
        }
        this.allowList = buildAllowList(ALLOWED_CLIENTS);
        this.server = http.createServer((req, res) => this.onHttp(req, res));
        // Drop hosts that are not allowed as soon as they connect, before any byte is parsed.
        this.server.on("connection", (socket) => {
            if (!this.allowedAddress(socket.remoteAddress)) socket.destroy();
        });
        // Every emitter gets an "error" listener: an unhandled "error" event throws, and a
        // throw here would take the whole Zigbee2MQTT process down.
        this.wss = new WebSocketServer({ server: this.server, maxPayload: MAX_FRAME });
        this.wss.on("error", (error) => this.log("error", `server error: ${error?.message ?? error}`));
        this.wss.on("connection", (ws, req) => this.onConnection(ws, req));
        try {
            await new Promise((resolve, reject) => {
                this.server.once("error", reject);
                this.server.listen(PORT, HOST, resolve);
            });
        } catch (error) {
            // Clean up and fail start(): Zigbee2MQTT logs a failed extension start and runs on.
            await this.closeServers();
            throw new Error(`[hue-entertainment] cannot listen on ${HOST}:${PORT}: ${error?.message ?? error}`);
        }
        this.server.on("error", (error) => this.log("error", `server error: ${error?.message ?? error}`));
        this.adapter.on("zclPayload", this.onZclPayload);
        this.controller.on("deviceAnnounce", this.onAnnounce);
        const kind = this.isZStack() ? "Z-Stack (native)" : "generic (experimental)";
        this.log("info", `listening on ws://${HOST}:${PORT}, adapter path: ${kind}`);
        if (!this.allowList) {
            this.log("warning", "ALLOWED_CLIENTS is empty: any host that reaches this port can connect");
        }
    }

    async stop() {
        this.adapter?.removeListener("zclPayload", this.onZclPayload);
        this.controller?.removeListener("deviceAnnounce", this.onAnnounce);
        for (const ws of this.clients) ws.terminate();
        this.clients.clear();
        await this.closeServers();
        this.log("info", "stopped");
    }

    async closeServers() {
        const wss = this.wss;
        const server = this.server;
        this.wss = undefined;
        this.server = undefined;
        await new Promise((resolve) => (wss ? wss.close(() => resolve()) : resolve()));
        await new Promise((resolve) => (server?.listening ? server.close(() => resolve()) : resolve()));
    }

    isZStack() {
        return typeof this.adapter?.znp?.request === "function";
    }

    // ---- device helpers ---------------------------------------------------

    isHue(device) {
        const manufacturer = (device?.manufacturerName ?? "").toLowerCase();
        return HUE_MANUFACTURERS.some((m) => manufacturer.includes(m));
    }

    hueLights() {
        const lights = [];
        for (const device of this.controller.getDevicesIterator()) {
            if (device.type === "Coordinator" || !this.isHue(device)) continue;
            const ep = device.getEndpoint(HUE_ENDPOINT);
            const entertainment = Boolean(ep?.inputClusters?.includes(ENTERTAINMENT_CLUSTER));
            const entity = this.zigbee.resolveEntity(device.ieeeAddr);
            lights.push({
                ieee: device.ieeeAddr,
                nwk: device.networkAddress,
                name: entity?.name ?? device.ieeeAddr,
                model: device.modelID ?? "",
                entertainment,
            });
        }
        return lights;
    }

    deviceByNwk(nwk) {
        return this.controller.getDeviceByNetworkAddress(nwk);
    }

    // ---- HTTP / websocket -------------------------------------------------

    allowed(req) {
        return this.allowedAddress(req.socket.remoteAddress);
    }

    allowedAddress(address) {
        if (!this.allowList) return true;
        const ip = (address ?? "").replace(/^::ffff:/, "");
        const family = net.isIPv4(ip) ? "ipv4" : net.isIPv6(ip) ? "ipv6" : undefined;
        return family !== undefined && this.allowList.check(ip, family);
    }

    onHttp(req, res) {
        try {
            this.handleHttp(req, res);
        } catch (error) {
            this.log("debug", `http request failed: ${error?.message ?? error}`);
            if (!res.headersSent) res.writeHead(500);
            res.end();
        }
    }

    handleHttp(req, res) {
        if (!this.allowed(req)) {
            res.writeHead(403).end();
            return;
        }
        if (req.method === "GET" && req.url?.split("?")[0] === "/devices") {
            res.writeHead(200, { "Content-Type": "application/json" });
            res.end(JSON.stringify(this.hueLights()));
            return;
        }
        res.writeHead(404).end();
    }

    onConnection(ws, req) {
        // First thing, before any early return: ws keeps reading frames from a connection
        // it is closing, and a malformed frame emits "error", which must never go unhandled.
        ws.on("error", (error) => {
            this.log("debug", `client error, closing: ${error?.message ?? error}`);
            ws.terminate();
        });
        if (!this.allowed(req)) {
            ws.close(1008, "not allowed");
            return;
        }
        if (this.clients.size >= MAX_CLIENTS) {
            this.log("warning", `refused client ${req.socket.remoteAddress}: already ${MAX_CLIENTS} connected`);
            ws.close(1013, "too many clients");
            return;
        }
        ws.inFlight = 0;
        ws.tokens = RATE_BURST;
        ws.refilledAt = Date.now();
        this.clients.add(ws);
        this.log("info", `client connected from ${req.socket.remoteAddress}`);
        ws.on("close", () => {
            this.clients.delete(ws);
            this.log("info", "client disconnected");
        });
        ws.on("message", (data, isBinary) => {
            if (!isBinary) return;
            try {
                this.onFrame(ws, Buffer.from(data));
            } catch (error) {
                this.log("debug", `frame dropped: ${error?.message ?? error}`);
            }
        });
        const hello = Buffer.from([PROTOCOL_VERSION, this.controller ? 0x01 : 0x00]);
        ws.send(Buffer.concat([header(NTF_HELLO, FRAME_NOTIFICATION, 0), hello]));
    }

    reply(ws, command, frameType, rid, body) {
        // send errors (socket gone meanwhile) go to the callback instead of being thrown
        if (ws.readyState === 1) ws.send(Buffer.concat([header(command, frameType, rid), body]), () => {});
    }

    onFrame(ws, data) {
        if (data.length < 3) return;
        const command = data[0];
        const word = data.readUInt16LE(1);
        const frameType = word & 0x03;
        const rid = word >> 2;
        if (frameType !== FRAME_REQUEST) return;
        const body = data.subarray(3);
        if (command !== CMD_SEND_UNICAST) {
            this.reply(ws, command, FRAME_RESPONSE, rid, Buffer.from([STATUS_UNKNOWN_COMMAND]));
            return;
        }
        this.onSendUnicast(ws, rid, body);
    }

    onSendUnicast(ws, rid, body) {
        const respond = (status) => this.reply(ws, CMD_SEND_UNICAST, FRAME_RESPONSE, rid, Buffer.from([status]));
        if (body.length < SEND_UNICAST_HEADER) return respond(STATUS_MALFORMED);
        const flags = body.readUInt8(0);
        const nwk = body.readUInt16LE(1);
        const profile = body.readUInt16LE(11);
        const cluster = body.readUInt16LE(13);
        const srcEp = body.readUInt8(15);
        const dstEp = body.readUInt8(16);
        const radius = body.readUInt8(18);
        const length = body.readUInt16LE(21);
        const asdu = body.subarray(SEND_UNICAST_HEADER, SEND_UNICAST_HEADER + length);
        if (asdu.length !== length) return respond(STATUS_MALFORMED);
        if (length > MAX_ASDU) return respond(STATUS_PAYLOAD_TOO_LONG);
        if (!this.controller || !this.adapter) return respond(STATUS_NOT_STARTED);
        const device = this.deviceByNwk(nwk);
        if (profile !== PROFILE_HA || dstEp !== HUE_ENDPOINT || !device || !this.isHue(device)) {
            return respond(STATUS_INVALID_REQUEST);
        }
        respond(STATUS_OK);
        const apsAck = Boolean(flags & FLAG_APS_ACK);
        const confirm = (status) => {
            this.reply(ws, NTF_SEND_CONFIRM, FRAME_NOTIFICATION, rid, Buffer.from([status]));
            if (apsAck) this.reply(ws, NTF_APS_ACK_CONFIRM, FRAME_NOTIFICATION, rid, Buffer.from([status]));
        };
        if (!this.takeSendSlot(ws)) {
            confirm(SEND_THROTTLED);
            return;
        }
        this.transmit(device, nwk, cluster, srcEp, radius, asdu, apsAck)
            .finally(() => {
                ws.inFlight -= 1;
            })
            .then((status) => {
                this.reply(ws, NTF_SEND_CONFIRM, FRAME_NOTIFICATION, rid, Buffer.from([status]));
                if (apsAck) this.reply(ws, NTF_APS_ACK_CONFIRM, FRAME_NOTIFICATION, rid, Buffer.from([status]));
            })
            .catch((error) => this.log("debug", `confirm to client failed: ${error?.message ?? error}`));
    }

    /** Reserve a send for this client: within its in-flight cap and its rate. */
    takeSendSlot(ws) {
        const now = Date.now();
        ws.tokens = Math.min(RATE_BURST, ws.tokens + ((now - ws.refilledAt) / 1000) * RATE_PER_S);
        ws.refilledAt = now;
        if (ws.inFlight >= MAX_IN_FLIGHT || ws.tokens < 1) {
            if (!ws.throttledLogged) {
                this.log("warning", "client exceeds the send limits, extra frames are dropped");
                ws.throttledLogged = true;
            }
            return false;
        }
        ws.tokens -= 1;
        ws.inFlight += 1;
        return true;
    }

    async transmit(device, nwk, cluster, srcEp, radius, asdu, apsAck) {
        try {
            if (this.isZStack()) return await this.transmitZStack(nwk, cluster, srcEp, radius, asdu, apsAck);
            return await this.transmitGeneric(device, nwk, cluster, srcEp, asdu);
        } catch (error) {
            this.log("debug", `send to 0x${nwk.toString(16)} failed: ${error?.message ?? error}`);
            return SEND_FAILED;
        }
    }

    /** Raw AF data request, bypassing herdsman's queue (no retries: real-time stream). */
    async transmitZStack(nwk, cluster, srcEp, radius, asdu, apsAck) {
        const znp = this.adapter.znp;
        // Share herdsman's transaction counter so our dataConfirm never resolves one of its waiters (and vice versa).
        let transid;
        if (typeof this.adapter.nextTransactionID === "function") {
            transid = this.adapter.nextTransactionID();
        } else {
            this.transId = (this.transId % 255) + 1;
            transid = this.transId;
        }
        const waiter = znp.waitFor(ZNP_AREQ, ZNP_AF, "dataConfirm", undefined, transid, undefined, CONFIRM_TIMEOUT_MS);
        try {
            await znp.request(
                ZNP_AF,
                "dataRequest",
                {
                    dstaddr: nwk,
                    destendpoint: HUE_ENDPOINT,
                    srcendpoint: srcEp || 1,
                    clusterid: cluster,
                    transid,
                    options: apsAck ? AF_ACK_REQUEST : 0,
                    radius: radius || 30,
                    len: asdu.length,
                    data: asdu,
                },
                waiter.ID,
            );
        } catch (error) {
            waiter.cancel?.();
            throw error;
        }
        try {
            const confirm = await waiter.start().promise;
            return confirm.payload.status === 0 ? SEND_SUCCESS : confirm.payload.status;
        } catch {
            return SEND_TIMEOUT;
        }
    }

    /** Other adapters: go through sendZclFrameToEndpoint with a pre-encoded frame. */
    async transmitGeneric(device, nwk, cluster, srcEp, asdu) {
        const frameControl = asdu[0];
        const manufacturerSpecific = Boolean(frameControl & 0x04);
        const tsn = asdu[manufacturerSpecific ? 3 : 1];
        const frame = {
            cluster: { ID: cluster, name: `0x${cluster.toString(16)}` },
            command: { ID: asdu[manufacturerSpecific ? 4 : 2], name: "raw", response: undefined },
            header: {
                transactionSequenceNumber: tsn,
                frameControl: { disableDefaultResponse: true, frameType: frameControl & 0x03, manufacturerSpecific },
                isGlobal: (frameControl & 0x03) === 0,
                isSpecific: (frameControl & 0x03) === 1,
            },
            payload: {},
            toBuffer: () => asdu,
        };
        await this.adapter.sendZclFrameToEndpoint(device.ieeeAddr, nwk, HUE_ENDPOINT, frame, CONFIRM_TIMEOUT_MS, true, true, srcEp || 1, PROFILE_HA);
        return SEND_SUCCESS;
    }

    // ---- notifications ----------------------------------------------------

    broadcast(command, body) {
        if (!this.clients.size) return;
        const frame = Buffer.concat([header(command, FRAME_NOTIFICATION, 0), body]);
        for (const ws of this.clients) if (ws.readyState === 1) ws.send(frame, () => {});
    }

    // Called from herdsman's event emitters: never let an error escape into herdsman.
    onZclPayload(payload) {
        try {
            this.forwardZclPayload(payload);
        } catch (error) {
            this.log("debug", `zclPayload not forwarded: ${error?.message ?? error}`);
        }
    }

    onAnnounce(event) {
        try {
            this.forwardAnnounce(event);
        } catch (error) {
            this.log("debug", `deviceAnnounce not forwarded: ${error?.message ?? error}`);
        }
    }

    forwardZclPayload(payload) {
        if (!this.clients.size || payload.wasBroadcast || payload.endpoint !== HUE_ENDPOINT) return;
        let nwk = payload.address;
        if (typeof nwk !== "number") {
            const device = this.controller.getDeviceByIeeeAddr(nwk);
            if (!device) return;
            nwk = device.networkAddress;
        }
        if (!this.isHue(this.deviceByNwk(nwk))) return;
        const lqi = payload.linkquality ?? 0;
        // No RSSI from herdsman: rough estimate from the LQI (only used to rank lights).
        const rssi = Math.max(-128, Math.min(0, Math.round(lqi / 255 * 70 - 100)));
        const data = Buffer.from(payload.data);
        const meta = Buffer.alloc(17);
        meta.writeUInt16LE(nwk, 0);
        meta.writeUInt16LE(0x0000, 2);
        meta.writeUInt8(0, 4);
        meta.writeUInt16LE(payload.groupID ?? 0, 5);
        meta.writeUInt16LE(PROFILE_HA, 7);
        meta.writeUInt16LE(payload.clusterID, 9);
        meta.writeUInt8(payload.endpoint, 11);
        meta.writeUInt8(payload.destinationEndpoint ?? 1, 12);
        meta.writeUInt8(lqi & 0xff, 13);
        meta.writeInt8(rssi, 14);
        meta.writeUInt16LE(data.length, 15);
        this.broadcast(NTF_RECEIVED_APS, Buffer.concat([meta, data]));
    }

    forwardAnnounce({ device } = {}) {
        if (!device || !this.isHue(device)) return;
        const body = Buffer.alloc(13);
        body.writeUInt16LE(device.networkAddress, 0);
        Buffer.from(device.ieeeAddr.replace(/^0x/, ""), "hex").reverse().copy(body, 2);
        body.writeUInt16LE(0xffff, 10);
        body.writeUInt8(0, 12);
        this.broadcast(NTF_DEVICE_JOINED, body);
    }
}
