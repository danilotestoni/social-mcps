const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const vm = require("node:vm");

class Element {
    constructor() {
        this.children = [];
        this.handlers = {};
    }
    append(child) { this.children.push(child); }
    replaceChildren() { this.children = []; }
    addEventListener(name, fn) { this.handlers[name] = fn; }
    get text() { return [this.textContent, ...this.children.map(child => child.text)].join("\n"); }
}

(async () => {
    const nodes = Object.fromEntries(["#open", "#status", "#refresh", "#report"].map(id => [id, new Element()]));
    let receive;
    let answer;
    let opened;
    const calls = [];
    const parent = {postMessage(message) {
        if (message.method === "ui/initialize") {
            queueMicrotask(() => receive({source:parent, data:{id:message.id, result:{}}}));
        } else if (message.method === "tools/call") {
            calls.push(JSON.parse(JSON.stringify(message.params)));
            queueMicrotask(() => receive({source:parent, data:{id:message.id, result:{structuredContent:answer}}}));
        }
    }};
    const context = {
        URL, setTimeout: () => 1, clearTimeout() {},
        window: {parent, addEventListener(_, fn) { receive = fn; },
                 openai: {openExternal({href}) { opened = href; }}},
        document: {querySelector:id => nodes[id], createElement:() => new Element()},
    };
    const html = readFileSync(process.argv[2] || "web/editorial-publication.html", "utf8");
    vm.runInNewContext(html.match(/<script>([\s\S]*?)<\/script>/)[1], context);
    const url = "https://example.com/editorial-review/signed";
    receive({source:parent, data:{method:"ui/notifications/tool-result",
        params:{structuredContent:{success:true, data:{review_url:url, news_id:"demo", review_id:"review"}}}}});
    assert.equal(nodes["#open"].href, url);
    answer = {success:true, data:{state:"running"}};
    nodes["#open"].handlers.click({preventDefault() {}});
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(opened, url);
    assert.match(nodes["#status"].textContent, /Publicando/);
    answer = {success:true, data:{state:"finished",
        published:{wordpress:{url:"https://example.com/noticia"}},
        unpublished:{facebook:{reason:"Canal sin autorizar.", payload:{text:"Texto para Facebook"}}}}};
    await nodes["#refresh"].handlers.click();
    assert.match(nodes["#report"].text, /WordPress/);
    assert.match(nodes["#report"].text, /Texto para Facebook/);
    assert.deepEqual(calls, Array(2).fill({name:"editorial_publication_status",
        arguments:{news_id:"demo", review_id:"review"}}));
    console.log("PASS: review opens and the chat report reads published links and unpublished copy");
})().catch(error => { console.error(error); process.exitCode = 1; });
