import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import freemarker.ext.dom.NodeModel;
import freemarker.template.Configuration;
import freemarker.template.Template;
import freemarker.template.TemplateExceptionHandler;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.StringReader;
import java.io.StringWriter;
import java.math.BigInteger;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.Executors;
import org.xml.sax.InputSource;

/**
 * Local testing only. Renders FreeMarker behind the same request and response format the agent
 * uses for Sculpt. It is not Sculpt: helpers and settings on the real server may differ.
 * Listens on 127.0.0.1 only, because it runs whatever template it is sent.
 */
public class LocalRenderer {
    /** Templates call JsonUtils.getJsonAsMap(input). */
    public static class JsonUtils {
        public Map<?, ?> getJsonAsMap(String text) { return (Map<?, ?>) new Json(text).read(); }
    }

    static String render(String text, Object input, Object properties, Object headers, boolean asMap) throws Exception {
        Configuration settings = new Configuration(Configuration.VERSION_2_3_32);
        settings.setTemplateExceptionHandler(TemplateExceptionHandler.RETHROW_HANDLER);
        settings.setLogTemplateExceptions(false);
        String source = input instanceof String ? (String) input : Json.write(input);
        Map<String, Object> model = new HashMap<>();
        // For XML output the agent expects Sculpt to expose input as a map (see runtime_client.py).
        model.put("input", asMap && !source.trim().startsWith("<") ? new Json(source).read() : source);
        model.put("JsonUtils", new JsonUtils());
        if (source.trim().startsWith("<")) model.put("xml", NodeModel.parse(new InputSource(new StringReader(source))));
        if (properties != null) model.put("additionalProperties", properties);
        if (headers != null) model.put("headers", headers);
        StringWriter out = new StringWriter();
        new Template("template", text, settings).process(model, out);
        return out.toString();
    }

    static void sculpt(HttpExchange exchange) throws IOException {
        Map<String, Object> answer = new LinkedHashMap<>();
        try {
            Map<?, ?> body = (Map<?, ?>) new Json(read(exchange.getRequestBody())).read();
            Map<?, ?> input = body.get("input") instanceof Map ? (Map<?, ?>) body.get("input") : Collections.emptyMap();
            boolean request = exchange.getRequestURI().getPath().endsWith("v3");
            String data = render((String) body.get("template"), request ? input.get("inputRequest") : body.get("responseObj"),
                    input.get("additionalProperties"), input.get("inputHeaders"),
                    String.valueOf(body.get("type")).endsWith("TOXML"));
            answer.put("st", true);
            answer.put("msg", "success");
            answer.put("data", data);
        } catch (Exception | StackOverflowError problem) {
            answer.put("st", false);
            answer.put("msg", "failure");
            answer.put("devErrorMessage", String.valueOf(problem.getMessage()));
        }
        send(exchange, answer);
    }

    static void send(HttpExchange exchange, Object answer) throws IOException {
        byte[] bytes = Json.write(answer).getBytes(StandardCharsets.UTF_8);
        exchange.getResponseHeaders().set("Content-Type", "application/json");
        exchange.sendResponseHeaders(200, bytes.length);
        exchange.getResponseBody().write(bytes);
        exchange.close();
    }

    static String read(InputStream in) throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buffer = new byte[8192];
        for (int n; (n = in.read(buffer)) > 0; ) out.write(buffer, 0, n);
        return new String(out.toByteArray(), StandardCharsets.UTF_8);
    }

    public static void main(String[] args) throws Exception {
        int port = args.length > 0 ? Integer.parseInt(args[0]) : 8090;
        HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", port), 0);
        server.setExecutor(Executors.newFixedThreadPool(4));
        server.createContext("/health", exchange -> {
            Map<String, Object> answer = new LinkedHashMap<>();
            answer.put("status", "UP");
            answer.put("service", "local-renderer");
            send(exchange, answer);
        });
        server.createContext("/sculpt/template/validate/v3", LocalRenderer::sculpt);
        server.createContext("/sculpt/template/validate/v2", LocalRenderer::sculpt);
        server.start();
        System.out.println("Local renderer ready on port " + port);
    }

    /** Small JSON reader and writer, so the renderer needs no extra libraries. */
    static class Json {
        private final String text;
        private int at;

        Json(String text) { this.text = text; }

        Object read() {
            Object value = value();
            space();
            if (at != text.length()) throw bad();
            return value;
        }

        private IllegalArgumentException bad() { return new IllegalArgumentException("Invalid JSON at character " + at); }

        private void space() { while (at < text.length() && Character.isWhitespace(text.charAt(at))) at++; }

        private char next() {
            space();
            if (at >= text.length()) throw bad();
            return text.charAt(at);
        }

        private void expect(char wanted) {
            if (next() != wanted) throw bad();
            at++;
        }

        private Object value() {
            char c = next();
            if (c == '{') {
                Map<String, Object> map = new LinkedHashMap<>();
                at++;
                if (next() == '}') { at++; return map; }
                while (true) {
                    if (next() != '"') throw bad();
                    String key = string();
                    expect(':');
                    map.put(key, value());
                    if (next() == ',') at++;
                    else { expect('}'); return map; }
                }
            }
            if (c == '[') {
                List<Object> list = new ArrayList<>();
                at++;
                if (next() == ']') { at++; return list; }
                while (true) {
                    list.add(value());
                    if (next() == ',') at++;
                    else { expect(']'); return list; }
                }
            }
            if (c == '"') return string();
            int start = at;
            while (at < text.length() && "+-.0123456789abcdefghijklmnopqrstuvwxyzE".indexOf(text.charAt(at)) >= 0) at++;
            String word = text.substring(start, at);
            if (word.equals("true")) return true;
            if (word.equals("false")) return false;
            if (word.equals("null")) return null;
            if (!word.matches("-?(0|[1-9]\\d*)(\\.\\d+)?([eE][+-]?\\d+)?")) throw bad();
            if (!word.matches("-?\\d+")) return Double.valueOf(word);
            BigInteger number = new BigInteger(word);
            if (number.bitLength() < 32) return number.intValue();
            return number.bitLength() < 64 ? (Object) number.longValue() : number;
        }

        private String string() {
            StringBuilder out = new StringBuilder();
            at++;
            while (true) {
                if (at >= text.length()) throw bad();
                char c = text.charAt(at++);
                if (c == '"') return out.toString();
                if (c != '\\') { out.append(c); continue; }
                if (at >= text.length()) throw bad();
                char escape = text.charAt(at++);
                int simple = "bfnrt".indexOf(escape);
                if (simple >= 0) out.append("\b\f\n\r\t".charAt(simple));
                else if (escape == 'u' && at + 4 <= text.length()) { out.append((char) Integer.parseInt(text.substring(at, at + 4), 16)); at += 4; }
                else if ("\"\\/".indexOf(escape) >= 0) out.append(escape);
                else throw bad();
            }
        }

        static String write(Object value) {
            StringBuilder out = new StringBuilder();
            write(value, out);
            return out.toString();
        }

        private static void write(Object value, StringBuilder out) {
            if (value instanceof Map) {
                out.append('{');
                String comma = "";
                for (Map.Entry<?, ?> entry : ((Map<?, ?>) value).entrySet()) {
                    out.append(comma);
                    write(String.valueOf(entry.getKey()), out);
                    out.append(':');
                    write(entry.getValue(), out);
                    comma = ",";
                }
                out.append('}');
            } else if (value instanceof List) {
                out.append('[');
                String comma = "";
                for (Object item : (List<?>) value) { out.append(comma); write(item, out); comma = ","; }
                out.append(']');
            } else if (value instanceof String) {
                out.append('"');
                for (char c : ((String) value).toCharArray()) {
                    if (c == '"' || c == '\\') out.append('\\').append(c);
                    else if (c < 32) out.append(String.format("\\u%04x", (int) c));
                    else out.append(c);
                }
                out.append('"');
            } else out.append(value);
        }
    }
}
