// Passive legacy-iptables counter reader. No setsockopt, packet capture, or
// packet verdict changes. Build with the router's Termux clang, run as root.
#include <arpa/inet.h>
#include <errno.h>
#include <linux/netfilter_ipv4/ip_tables.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define HOME_DIR "/data/data/com.termux/files/home"
#define STATE HOME_DIR "/router-data/admin/"
#define MAX_CLIENTS 1024

struct client { uint32_t ip; uint64_t up, down; bool have_up, have_down; };
struct sample {
    struct client clients[MAX_CLIENTS];
    size_t count;
    uint64_t local_up, local_down;
    bool have_local_up, have_local_down;
};
struct table { struct ipt_getinfo info; struct ipt_get_entries *entries; };

static bool load_table(int fd, const char *name, struct table *table) {
    memset(table, 0, sizeof(*table));
    snprintf(table->info.name, sizeof(table->info.name), "%s", name);
    socklen_t len = sizeof(table->info);
    if (getsockopt(fd, SOL_IP, IPT_SO_GET_INFO, &table->info, &len)) return false;
    if (table->info.size > 4 * 1024 * 1024) return false;
    len = sizeof(*table->entries) + table->info.size;
    table->entries = calloc(1, len);
    if (!table->entries) return false;
    snprintf(table->entries->name, sizeof(table->entries->name), "%s", name);
    table->entries->size = table->info.size;
    if (getsockopt(fd, SOL_IP, IPT_SO_GET_ENTRIES, table->entries, &len)) {
        free(table->entries); table->entries = NULL; return false;
    }
    return true;
}
static struct client *client_for(struct sample *s, uint32_t ip, bool add) {
    for (size_t i = 0; i < s->count; ++i) if (s->clients[i].ip == ip) return &s->clients[i];
    if (!add || s->count == MAX_CLIENTS) return NULL;
    struct client *c = &s->clients[s->count++]; c->ip = ip; return c;
}
static bool read_table(struct table *table, bool raw, const char *wan, const char *lan, struct sample *s) {
    unsigned size = table->info.size, targets[4] = {0};
    const char *names[] = {"OP7_TRAFFIC_UP", "OP7_TRAFFIC_DOWN", "OP7_TRAFFIC_LOCAL_IN", "OP7_TRAFFIC_LOCAL_OUT"};
    char chain[32] = "";
    bool jumps[4] = {false};
    for (unsigned off = 0; off < size;) {
        struct ipt_entry *e = (void *)((char *)table->entries->entrytable + off);
        if (size - off < sizeof(*e) || e->next_offset < sizeof(*e) || e->next_offset > size - off ||
            e->target_offset < sizeof(*e) || e->target_offset + sizeof(struct xt_entry_target) > e->next_offset) return false;
        struct xt_entry_target *t = (void *)((char *)e + e->target_offset);
        if (t->u.user.target_size < sizeof(*t) || e->target_offset + t->u.user.target_size > e->next_offset) return false;
        if (!strncmp(t->u.user.name, XT_ERROR_TARGET, sizeof(t->u.user.name))) {
            if (t->u.user.target_size < sizeof(struct xt_error_target)) return false;
            snprintf(chain, sizeof(chain), "%.*s", (int)sizeof(((struct xt_error_target *)t)->errorname), ((struct xt_error_target *)t)->errorname);
            for (int i = 0; i < 4; ++i) if (!strcmp(chain, names[i])) targets[i] = off + e->next_offset;
        } else if (!t->u.user.name[0] && t->u.user.target_size >= sizeof(struct xt_standard_target) &&
                   ((struct xt_standard_target *)t)->verdict == IPT_RETURN) {
            if (raw && !strcmp(chain, names[0]) && e->ip.smsk.s_addr == UINT32_MAX) {
                struct client *c = client_for(s, e->ip.src.s_addr, true);
                if (!c || c->have_up) return false;
                c->have_up = true; c->up = e->counters.bcnt;
            } else if (!raw && !strcmp(chain, names[1]) && e->ip.dmsk.s_addr == UINT32_MAX) {
                struct client *c = client_for(s, e->ip.dst.s_addr, true);
                if (!c || c->have_down) return false;
                c->have_down = true; c->down = e->counters.bcnt;
            } else if (!raw && !strcmp(chain, names[2])) {
                // The legacy ABI exposes an implicit terminal RETURN in
                // addition to the explicit rule shown by iptables-save.
                s->have_local_down = true; s->local_down += e->counters.bcnt;
            } else if (!raw && !strcmp(chain, names[3])) {
                s->have_local_up = true; s->local_up += e->counters.bcnt;
            }
        }
        off += e->next_offset;
    }
    const unsigned hooks[] = {NF_INET_PRE_ROUTING, NF_INET_POST_ROUTING, NF_INET_LOCAL_IN, NF_INET_LOCAL_OUT};
    for (unsigned off = 0; off < size;) {
        struct ipt_entry *e = (void *)((char *)table->entries->entrytable + off);
        struct xt_entry_target *t = (void *)((char *)e + e->target_offset);
        if (!t->u.user.name[0] && t->u.user.target_size >= sizeof(struct xt_standard_target)) {
            int verdict = ((struct xt_standard_target *)t)->verdict;
            for (int i = raw ? 0 : 1; i < (raw ? 1 : 4); ++i) {
                const char *iface = i < 2 ? lan : wan;
                const char *observed = i == 0 || i == 2 ? e->ip.iniface : e->ip.outiface;
                unsigned hook = hooks[i];
                if (targets[i] && verdict == (int)targets[i] && !strncmp(iface, observed, IFNAMSIZ) &&
                    off >= table->info.hook_entry[hook] && off <= table->info.underflow[hook]) jumps[i] = true;
            }
        }
        off += e->next_offset;
    }
    for (int i = raw ? 0 : 1; i < (raw ? 1 : 4); ++i) if (!jumps[i]) return false;
    return true;
}
static bool missing_clients(struct sample *s, const char *lan) {
    const char *paths[] = {"/proc/net/arp", HOME_DIR "/router-data/dnsmasq/dnsmasq.leases"};
    for (int i = 0; i < 2; ++i) {
        FILE *f = fopen(paths[i], "r"); if (!f) continue;
        char line[512], ip[64], iface[64]; bool missing = false;
        while (fgets(line, sizeof(line), f)) {
            if (i == 0) {
                if (sscanf(line, "%63s %*s %*s %*s %*s %63s", ip, iface) != 2 || strcmp(iface, lan)) continue;
            } else if (sscanf(line, "%*s %*s %63s", ip) != 1) continue;
            struct in_addr addr;
            if (inet_pton(AF_INET, ip, &addr) == 1 && !client_for(s, addr.s_addr, false)) { missing = true; break; }
        }
        fclose(f); if (missing) return true;
    }
    return false;
}
static bool publish(struct sample *s, const char *epoch, const char *wan, const char *lan, uid_t uid, gid_t gid) {
    char tmp[] = STATE ".traffic-counters.XXXXXX";
    int fd = mkstemp(tmp); if (fd < 0) return false;
    bool ok = fchown(fd, uid, gid) == 0;
    FILE *f = fdopen(fd, "w");
    if (!f) { close(fd); unlink(tmp); return false; }
    fprintf(f, "v1 %s %lld %s %s\n", epoch, (long long)time(NULL), wan, lan);
    for (size_t i = 0; i < s->count; ++i) {
        struct client *c = &s->clients[i]; struct in_addr addr = {.s_addr = c->ip}; char ip[INET_ADDRSTRLEN];
        if (!c->have_up || !c->have_down || !inet_ntop(AF_INET, &addr, ip, sizeof(ip))) { ok = false; break; }
        fprintf(f, "up %s %llu\ndown %s %llu\n", ip, (unsigned long long)c->up, ip, (unsigned long long)c->down);
    }
    fprintf(f, "local-up - %llu\nlocal-down - %llu\n", (unsigned long long)s->local_up, (unsigned long long)s->local_down);
    if (ferror(f)) ok = false;
    if (fclose(f)) ok = false;
    if (ok && rename(tmp, STATE "traffic-counters") == 0) return true;
    unlink(tmp); return false;
}
int main(int argc, char **argv) {
    unsigned uid, gid;
    bool probe = argc == 6 && !strcmp(argv[5], "--probe");
    if ((argc != 5 && !probe) || sscanf(argv[4], "%u:%u", &uid, &gid) != 2) return 2;
    int sock = socket(AF_INET, SOCK_RAW, IPPROTO_RAW); if (sock < 0) { perror("traffic socket"); return 1; }
    for (int iteration = 0; iteration < 60; ++iteration) {
        char physical[64], lan[64], wan[64]; FILE *interfaces = fopen(STATE "active-interfaces", "r");
        if (!interfaces) break;
        int n = fscanf(interfaces, "%63s %63s %63s", physical, lan, wan); fclose(interfaces);
        if (n != 3 || strcmp(wan, argv[2]) || strcmp(lan, argv[3])) break;
        struct table raw = {0}, mangle = {0}; struct sample s = {0};
        bool ok = load_table(sock, "raw", &raw) && load_table(sock, "mangle", &mangle);
        if (ok) ok = read_table(&raw, true, wan, lan, &s) && read_table(&mangle, false, wan, lan, &s);
        free(raw.entries); free(mangle.entries);
        if (!ok || !s.have_local_up || !s.have_local_down || missing_clients(&s, lan)) {
            close(sock); return probe ? 3 : 0;
        }
        if (probe) {
            printf("local %llu %llu\n", (unsigned long long)s.local_up, (unsigned long long)s.local_down);
            for (size_t i = 0; i < s.count; ++i) {
                struct in_addr addr = {.s_addr = s.clients[i].ip}; char ip[INET_ADDRSTRLEN];
                if (!inet_ntop(AF_INET, &addr, ip, sizeof(ip))) { close(sock); return 3; }
                printf("%s %llu %llu\n", ip, (unsigned long long)s.clients[i].up, (unsigned long long)s.clients[i].down);
            }
            close(sock); return 0;
        }
        if (!publish(&s, argv[1], wan, lan, uid, gid)) { perror("traffic publish"); close(sock); return 1; }
        sleep(5);
    }
    close(sock); return 0;
}
