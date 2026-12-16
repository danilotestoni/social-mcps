const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const vm = require("node:vm");
const flush = () => new Promise(resolve => setImmediate(resolve));

class Element {
    children = [];
    handlers = {};
    append(node) { this.children.push(node); }
    replaceChildren() { this.children = []; }
    addEventListener(name, fn) { this.handlers[name] = fn; }
    focus() {}
    select() {}
    click() { this.onclick?.(); }
}

(async () => {
    const nodes = new Map(), events = {}, calls = [];
    const el = key => {
        if (!nodes.has(key)) nodes.set(key, new Element());
        return nodes.get(key);
    };
    const data = {news_id:"demo", review_id:"review", news_revision:1, image_revision:2,
        title:"<img src=untrusted>", approved:false, authorized_channels:[],
        image:{url:"https://site.test/editorial-asset/signed",dimensions:[400,400],format:"image/png"},
        variants:{}, blocked_channels:{}, published:{}, unpublished:{threads:{payload:{text:"Texto"}}}};
    let failed = false;
    const respond = payload => events.message({source:parent, origin:"https://host.test",
        data:{jsonrpc:"2.0", ...payload}});
    const parent = {postMessage(message) {
        calls.push(message);
        if (message.method === "ui/initialize") queueMicrotask(() => respond({id:message.id, result:{hostContext:{theme:"dark"}}}));
        if (message.method === "tools/call") queueMicrotask(() => respond({id:message.id,
            result:{structuredContent:{success:true, data:{...data}}}}));
        if (message.method === "ui/message") queueMicrotask(() => respond(failed
            ? {id:message.id, error:{code:-32500}}
            : {id:message.id, result:{}}));
    }};
    const html = readFileSync(process.argv[2] || "web/editorial-review.html", "utf8");
    const context = {URL, setTimeout:() => 1, clearTimeout() {}, navigator:{},
        document:{getElementById:el, createElement:() => new Element(), documentElement:{style:{}}},
        window:{parent, addEventListener(name, callback) { events[name]=callback; }}};
    vm.runInNewContext(html.match(/<script>([\s\S]*)<\/script>/)[1], context);
    await flush();
    respond({method:"ui/notifications/tool-result", params:{structuredContent:{success:true, data:{
        news_id:"demo", review_id:"review", review_url:"https://site.test/editorial-review/signed"}}}});
    await flush();
    assert.equal(el("title").textContent, data.title);
    assert.match(el("status").textContent,/Pendiente de revisión/);
    assert.equal(calls.filter(call => call.method === "ui/message").length, 0);
    el("approve").onclick();
    assert.match(el("fallback").href, /channel=threads/);
    data.approved = true;
    data.authorized_channels = ["threads"];
    failed = true;
    events.focus();
    await flush();
    assert.match(el("status").textContent, /sigue registrada/);
    failed = false;
    await el("continue").onclick();
    const messages = calls.filter(call => call.method === "ui/message");
    assert.equal(messages.length, 2);
    assert.match(messages[1].params.content[0].text, /editorial_resolve/);
    assert.doesNotMatch(messages[1].params.content[0].text, /signed/);
    assert.ok(calls.filter(call => call.method === "tools/call").every(call => call.params.name === "editorial_review_state"));
    assert.match(el("status").textContent,/Publicación pendiente de confirmación/);
    console.log("PASS: inline review, safe fallback, persistent approval, failed continuation and retry");
})().catch(error => { console.error(error); process.exitCode = 1; });
