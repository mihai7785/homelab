# Marketing poster — v1 în funcțiune; v2 programare propusă

**Stare:** secțiunea v2 de mai jos este o propunere pentru review; nu schimbă
serviciul live și nu autorizează merge, build/import de imagine, migrarea
ledgerului sau publicarea vreunei postări. Mihai face merge-urile. Restul
documentului descrie contractul v1 deja implementat, **cu excepția
suprascrierilor explicite din secțiunea v2**. Data propunerii: 2026-12-03.

## V2 — programare legată de aprobarea umană

### Contractul `meta.json` și ora României

- `scheduled_at` este opțional. Absent sau `null` JSON înseamnă exact
  comportamentul v1: apăsarea explicită „Publică” execută imediat verificarea
  și apoi publicarea. Absent și `null` au același hash canonic (ambele folosesc
  marcajul de absență); trecerea la sau de la o valoare non-null schimbă
  hash-ul. O valoare non-null trebuie să fie un șir ISO 8601 valid cu dată, oră
  și offset numeric explicit, de exemplu `2026-12-05T10:00:00+02:00`. **Nu**
  accepta șiruri malformate, tipuri non-șir, timestamp fără offset,
  `Z`/UTC ca oră locală ori fus furnizat de draft. Zona de interpretare este
  **întotdeauna `Europe/Bucharest`** (IANA tzdata); offsetul `+02:00`/`+03:00`
  trebuie să corespundă exact acelei zone la instantul declarat. Normalizează
  pentru comparații și timer la UTC, dar păstrează șirul original în pachetul
  aprobat. Respinge explicit orele locale inexistente la trecerea la ora de
  vară; la ora repetată de toamnă, offsetul distinge cele două instante
  (`03:30+03:00` vs `03:30+02:00`). Date/offseturi invalide nu produc card
  cu buton de aprobare. Ziua săptămânii se calculează, nu se copiază din text:
  5 decembrie **2026 este sâmbătă**.
- Digestul canonic v2 are un domeniu nou față de v1, cu câmpul `scheduled_at`
  încadrat cu lungime: octeții UTF-8 exacți ai șirului sau un marker distinct
  pentru absență. Include în continuare identitatea draftului, platforma,
  formatul, numele media și octeții exacți ai textului și media. Orice editare
  a textului, media ori **orice schimbare de `scheduled_at`**, inclusiv o
  rescriere echivalentă temporal, schimbă aprobarea. Salvează în snapshotul
  imutabil șirul și instantul UTC calculate, plus revizia Git/bloburile;
  recalculează hash-ul și revalidează versiunea curentă înainte de orice
  apel Meta. Nu reutiliza hash-uri/carduri v1 pentru autorizarea v2.

### Card, aprobarea slotului și retragerea

- Cardul afișează data locală completă, ziua săptămânii, ora și zona:
  `Programat: sâmbătă 5 dec 2026, 10:00 (Europe/Bucharest, UTC+02:00)`.
  Include în continuare media/textul integral, destinația, hash-ul, revizia
  și butoanele cu nonce opace legate de utilizator/chat/mesaj și versiune.
  Pentru o oră viitoare, „Publică” **aprobă acel slot**, nu face apel Meta
  acum. Persistă tranzacțional `scheduled` cu `draft_id`, hash v2, sursă,
  instant UTC, snapshot și dovada callbackului; rezervă slotul unic per
  `draft_id`, trimite confirmarea cu ora locală și oferă „Retrage” legat de
  aceeași încercare. Nu pune media în R2 înainte de ora de execuție.
- „Retrage” este disponibil pentru o încercare programată încă nepublicată,
  numai pentru Mihai prin callback nou, one-shot. În aceeași tranzacție
  marchează încercarea `withdrawn`, eliberează slotul și blochează
  **reemiterea automată pentru acel `draft_id`**, inclusiv după un commit nou;
  dezactivează butonul și confirmă anularea fără card de înlocuire. Un viitor
  rearm explicit cere o acțiune/decizie nouă a lui Mihai, nu o editare în
  repo. Dacă `publishing`, `published` ori `outcome_unknown` există deja,
  retragerea este refuzată; nu promite oprirea unui apel Meta deja transmis.
- Dacă `scheduled_at <= now` **la emiterea sau apăsarea cardului**, nu îl
  programa și nu publica automat. Cardul spune clar că ora a trecut și oferă
  **„Publică acum”** (aprobare nouă, explicită, pentru publicare imediată
  după reverificări) sau „Retrage”; vechiul „Publică” nu se convertește tacit
  în „Publică acum”. Dacă ora trece în timp ce cardul este deschis, callbackul
  „Publică” este refuzat fără efect și se emite un card corect, cu aceleași
  două alegeri. `scheduled_at` rămâne parte din digest chiar și pe calea
  „Publică acum”.

### Ceas, modificări, execuție și recuperare

- Timerul persistent se bazează pe instantul UTC al slotului aprobat, nu pe
  offsetul curent al hostului. Cât timp procesul este activ și Git/ledgerul
  funcționează, se trezește la următorul slot (nu așteaptă un poll întreg)
  și procesează cel mult o încercare pentru acel `draft_id`. Înainte de
  primul apel Meta face refetch/reconciliere completă `origin/main` și
  `poster-results`, verifică statusul `aprobat`, hash-ul v2 și snapshotul,
  apoi trece atomic `scheduled -> publishing`. Doar atunci încarcă media
  temporară R2 dacă este necesar. O schimbare de commit nelegată de pachet
  poate impune revalidare conservatoare, dar **nu** publică pe baza unui
  checkout vechi sau a statusului din repo ca dovadă a aprobării.
- La fiecare poll, pentru o încercare încă `scheduled`, dacă textul, media,
  `scheduled_at` ori statusul/eligibilitatea se schimbă sau dispare, anulează
  durabil aprobarea/slotul înainte de orice nouă emitere, dezactivează
  „Retrage”, trimite un mesaj scurt cu `draft_id` și motivul fără conținut
  sensibil și emite un card nou **numai dacă noua versiune este eligibilă**.
  Același control este obligatoriu la scadență (nu doar la poll); un callback
  vechi nu poate reprograma. Dacă noua versiune nu este eligibilă, anunță
  anularea fără card. Dacă schimbarea are loc după primul apel Meta posibil,
  rezultatul este ambiguu și se reconciliază manual; nu se pretinde anulare
  retroactivă și nu există retry orb.
- Dacă serviciul repornește când slotul este încă în viitor, păstrează
  aprobarea și o revalidează față de Git și `poster-results` înainte de a
  rearma timerul; ledgerul/ID-ul/PVC-ul existente rămân. Dacă ora a fost
  **ratată în timpul opririi sau al unei erori Git/reconciliere**, nu publica
  târziu din aprobare veche: marchează `missed`/blochează slotul, anunță
  Mihai și cere un **nou** card „Publică acum” / „Retrage”. Nu se face
  catch-up automat la restart sau după restabilirea rețelei. O revalidare
  eșuată ori un rezultat extern ambiguu rămâne fail-closed. Verifică și
  identitatea ledgerului, istoricul încercărilor și rezultatele existente
  înainte de a procesa orice callback, inclusiv după restore PBS.
- Migrarea ledgerului v1 (schema curentă 2) la v2 este explicită,
  tranzacțională și testată pe o copie offline: păstrează `ledger_id`,
  încercările/sloturile istorice, `published/` și obiectele R2; invalidează
  cardurile v1 încă deschise, dar **nu** reprogramează sau republică un draft
  deja publicat. Dacă schema/datele nu sunt compatibile, refuză pornirea
  (fail-closed), fără inițializare nouă sau ștergere de PVC. Un rollout live
  ulterior necesită backupul/planul de migrare verificat separat și PR
  GitOps cu imaginea v2 construită/importată înainte de merge; PR-ul de cod
  nu schimbă manifestul live.
- Rezultatele **publicărilor efective** continuă să fie scrise exclusiv în
  `poster-results:published/<draft_id>.json`, fără PR per postare. O aprobare
  programată, anulată sau retrasă fără apel Meta se înregistrează în ledger
  și audit/Telegram, nu se falsifică drept `published`; păstrează contractul
  pentru publicări, `outcome_unknown`, deduplicarea per draft și reconcilierea.

### Teste v2 înainte de orice rollout

- TDD offline, cu ceas și Git/Telegram/Meta/R2 simulate: absent = imediat;
  programare viitoare = card/confirmare fără apel Meta/R2 până la scadență;
  o singură publicare la slot după revalidare; toate formele ISO invalide,
  ziua săptămânii, ora de vară inexistentă și ora repetată cu ambele offseturi.
- Modificări separate ale textului, media și `scheduled_at` **după aprobare**:
  vechea încercare este anulată, zero apeluri Meta, mesaj de anulare și un
  singur card nou pentru versiunea eligibilă; fără card când e retrasă din
  eligibilitate. Testează și schimbarea între ultimul poll și scadență.
- „Retrage” valid/fals/duplicat/concurent cu scadența, lipsa cardului de
  înlocuire chiar după commit nou, ora deja trecută la emitere/callback,
  downtime la scadență, restart înainte de scadență, Git indisponibil,
  migrarea pe copia ledgerului v1 cu ID păstrat și publicări istorice
  nereemise. În dry-run, exercită aceleași tranziții fără **niciun** apel
  Meta/R2 ori scriere în `poster-results`; nu folosi postări reale în teste.

---

## Contractul v1 păstrat (istoric; v2 suprascrie programarea)

**Stare v1:** specificație aprobată 2026-12-02, implementată în
`apps/marketing-poster/` și instalată ulterior în `live`. Referințele de mai
jos la „fără programare” și „DRY-RUN implicit” descriu doar v1, nu sunt
instrucțiuni de rollout v2.

## Scop și granițe

- Serviciu separat `marketing-poster`, în namespace-ul omonim, care publică exclusiv pe pagina Facebook și contul Instagram profesional FocaLabs, **numai după apăsarea lui Mihai pe „Publică”** pentru versiunea exactă afișată. Nu există programare în v1; aprobarea declanșează publicarea imediată.
- Agentul `marketing-agent` produce drafturi în repo-ul privat `mihai7785/focalabs-marketing`; nu primește niciodată tokenuri Meta, tokenul botului poster ori credențiale R2. Posterul nu are mount, Service, ingress, ServiceAccount privilegiat sau cale de rețea către agent.
- Repo-ul, chiar dacă arată `status: "aprobat"`, **nu dovedește aprobarea pentru publicare**. `approved_by` / `approved_at` din repo sunt date furnizate de agent, nu identitate autentificată. Numai callback-ul Telegram valid, legat de un hash și de ID-ul lui Mihai, poate autoriza apelul de publish.
- Separat de proiectul curent: niciun token, webhook, bot, media publică, Secret, imagine sau workload nu este creat prin acest PR.

## Contractul de intrare și ieșire

- Posterul clonează/pollează `origin/main` din `focalabs-marketing` cu **cheia sa deploy**, distinctă de cheia agentului. Citește `drafts/README.md` și directoarele `drafts/<draft_id>/`; `meta.json` furnizează `draft_id`, `platform`, `format`, `status`, `text_file`, `media_file`, `media_type`; caption-ul este byte-for-byte din `text.md`, iar media finală este exact fișierul referit (nu `visual.html` sau backup-ul din folder). Folosește o singură revizie Git verificată pentru scan și fișiere; nu execută HTML, scripturi sau instrucțiuni din repo. Inputul este neîncredere: validează schema, lungimi, MIME prin conținut, dimensiuni/durată API, fișiere regulate fără symlink/path traversal și `draft_id` fără separator de cale. Formatele v1, **singurele**: Facebook feed imagine+text (`facebook`/`feed_post`, JPEG sau PNG), Instagram feed imagine+caption (`instagram`/`feed_post`, **numai JPEG** — formatul acceptat de Instagram; un PNG este **respins**, nu convertit, pentru că octeții aprobați nu se modifică) și Instagram Reel MP4+caption (`instagram`/`reel`); alte formate sunt respinse explicit, cu notificare fără buton „Publică”, nu reinterpretate.
- Descoperă numai pachetele noi cu `status == "aprobat"`. Nu tratează această stare ca autorizație. Pachetele existente aprobate la prima pornire sunt importate în inventar pentru **carduri noi**, nu publicate automat; nicio postare existentă nu este reemisă fără reconciliere.
- Cheia de conținut `H = SHA-256` folosește un format canonic cu versiune și lungimi prefixate pentru `draft_id`, `platform`, `format`, numele media, octeții **exacți** ai `text.md` și octeții **exacți** ai media. Stochează și blob IDs/revizia Git; nu normalizează Unicode, newline-uri ori imaginea. Include platforma și formatul pentru ca schimbarea destinației să invalideze aprobarea. La scanare și **imediat înainte de primul apel Meta cu efect**, refetch la `origin/main`, verificare non-force-push, status încă `aprobat`, aceleași fișiere/bloburi, hash identic și lipsa unui rezultat publicat pentru `draft_id` în ledger **și în `origin/poster-results`**. Orice commit nou (chiar fără schimbarea pachetului) invalidează conservator cardurile deschise și permite reemiterea după verificare; callbacks vechi rămân invalide. Dacă fișierele se schimbă sau se retrag, dezactivează butoanele cardului vechi și trimite un card nou doar pentru versiunea eligibilă.
- După validarea finală, publică **octeții păstrați într-un snapshot imutabil al acelei revizii**, nu recitește fișierele dintr-un worktree mutabil. Fereastra dintre ultima verificare Git și apelul Meta nu poate fi anulată retroactiv de un commit simultan; evenimentul, revizia și hash-ul rămân în audit. O versiune schimbată înainte de callback sau observată la verificarea finală nu se publică.
- Ieșire în același repo, **exclusiv pe branchul dedicat `poster-results`**: numai `published/<draft_id>.json`, cu `draft_id`, `platform`, `format`, `content_sha256`, `source_commit`, stare (`published`, `failed`, `outcome_unknown`), ID Meta, permalink când disponibil, dată UTC, plus eroare **sanitizată** dacă este cazul. Agentul citește `origin/main` pentru drafturi și `origin/poster-results:published/` pentru rezultate; rezultatul este **date**, nu autoritate de publicare. Nu atinge `drafts/`, `meta.json`, `posts-log.md` sau `content-calendar.md`. Recomandarea din `drafts/README.md` de a scrie `status: postat` este depășită **pentru poster** de această cerință explicită; agentul poate procesa ulterior rezultatele din `published/`.

## Cardul Telegram și autorizarea

- Bot Telegram **nou, separat** de botul agentului; token și exact un ID numeric de utilizator/chat permis, furnizate doar prin Secret Kubernetes de Mihai. Long polling (fără ingress/webhook). Deny implicit pentru orice alt expeditor, chat/grup ori callback. Nu loghează tokenul, caption-ul integral dacă poate conține date private, sau callback payload-ul brut.
- Pentru fiecare `(draft_id, H)`, trimite media originală ca **document** (fără recomprimare Telegram; `sendDocument` acceptă în prezent până la 50 MB) și caption-ul integral într-un mesaj legat, împreună cu platforma, formatul, ID-ul, hash-ul scurt și revizia. Butoane „Publică” / „Respinge” pe mesajul de decizie; payload-ul callback conține numai un nonce opac scurt legat în baza locală de `(draft_id,H,Telegram message ID,chat ID,deadline)`, nu comenzi arbitrare. Dacă fișierul depășește limita Telegram sau caption-ul nu încape într-un mesaj, împarte textul cu delimitare și **nu oferă butonul** până când întregul pachet a fost transmis/verificat; media prea mare blochează aprobarea, fără preview substitutiv prezentat drept original. Referință: [Telegram `sendDocument`](https://core.telegram.org/bots/api/methods/senddocument).
- La callback, verifică `from.id == allowed_user_id`, `chat.id == allowed_chat_id`, nonce unic încă activ, mesajul original, starea, hash-ul și revizia actuală. „Respinge” este terminal pentru acea versiune; „Publică” este one-shot. Răspunde vizibil pe Telegram cu rezultat sau blocaj. Apăsări repetate, callback expirat, schimbări de fișiere, alt utilizator sau alt chat nu fac apel Meta. Nu există cale de aprobare prin simpla editare Git, prin mesaje text Telegram sau prin flag de mediu. Fiecare card este legat de modul în care a fost emis: la schimbarea `dry-run` ↔ `live` toate cardurile deschise sunt invalidate la pornire, iar un card DRY-RUN nu poate publica niciodată. În DRY-RUN, „Publică” rulează toate verificările, dar serviciul nu deține client Meta, R2 sau scriere pe `poster-results`.
- Pentru o versiune aprobată, ledger-ul local persistă `approval_received -> publishing -> published|failed|outcome_unknown`, cu unicitate `(draft_id,H,platform)` pentru încercări și o **rezervare unică per `draft_id` în stările `publishing`, `published`, `outcome_unknown`** (index/lock tranzacțional, istoric de încercări separat); tranzacția rezervă un singur slot de publicare per `draft_id` înaintea apelului Meta. Nici o versiune nouă nu primește card activ sau publish cât timp o versiune veche este `publishing`, `published` ori `outcome_unknown`; după `failed`, reluarea cere verificare și un card nou, niciodată retry automat. La timeout după transmiterea unui request de publish, **nu repetă automat**: interoghează ID-ul/containerul/istoricul Meta când este posibil; dacă nu poate dovedi rezultatul, marchează `outcome_unknown`, anunță Mihai și cere reconciliere manuală. Nu promite exactly-once în fața unei erori de rețea ambigue.

## Apeluri Meta și media

- Facebook: Page API (`/{page-id}/photos` pentru imagine/caption, cu bytes originali prin multipart `source`; `/{page-id}/feed` pentru tipurile suportate), explicit `published=true` în fluxul real. Folosește tokenul/identitatea autorizată pentru pagina exactă, verifică `page_id`, răspunsul și permalink-ul. Posterul trimite fișierele exacte aprobate, dar Meta poate recomprima/transcoda media publicată; nu promitem identitate byte-for-byte a reprezentării pe platformă. Niciun fallback la profil personal sau altă pagină.
- Instagram: Instagram Graph API **cu Facebook Login**, doar contul profesional legat de pagina așteptată. Pentru imagine, `POST /{ig-user-id}/media` folosește `image_url` pe un URL accesibil public de Meta, apoi așteaptă starea containerului și `POST /{ig-user-id}/media_publish`. Documentația spune explicit că Meta descarcă imaginea de la URL; **nu documentează upload local direct de imagine** în acest flux. Pentru Reels, documentația oficială descrie și **upload direct/resumable**: container `media_type=REELS&upload_type=resumable`, bytes trimiși la `rupload.facebook.com/ig-api-upload/{container-id}`, verificare `status_code`, apoi `media_publish`; deci R2 nu este necesar pentru MP4-ul Reel în acest traseu. Alternativa `video_url` ar necesita un URL public. Nu confunda crearea containerului cu publicarea; doar `media_publish` după callback verificat. Referințe oficiale: [Instagram publishing](https://developers.facebook.com/documentation/instagram-platform/content-publishing), [upload video direct](https://developers.facebook.com/documentation/instagram-platform/content-publishing/resumable-uploads), [IG media](https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/media).
- Pentru **imagini Instagram**, Mihai a aprobat găzduirea temporară R2, dar **nu creăm nimic prin acest PR**. Creează un bucket dedicat `focalabs-poster-ig-temp`, fără alte fișiere. Creează în Cloudflare R2 → API Tokens un **Account API token** numit `focalabs-poster-ig-temp-rw`, permisiune **Object Read & Write**, **Specific buckets: numai `focalabs-poster-ig-temp`** (nu Admin, nu All buckets). Cloudflare furnizează `Access Key ID`, `Secret Access Key` și endpoint S3 `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`; acest tip de permisiune funcționează cu API-ul S3, nu cu REST API-ul Cloudflare. Cheile sunt pentru `PutObject`/`HeadObject`/`DeleteObject` și rămân exclusiv în Secretul posterului; chiar și acest token poate lista/șterge toate obiectele **din acel bucket**, nu poate fi restrâns la un prefix. Nu trimite valorile în chat/Git. Referințe: [R2 API tokens](https://developers.cloudflare.com/r2/api/tokens/), [R2 S3 compatibility](https://developers.cloudflare.com/r2/api/s3/api/).
- **Decizie 2026-12-02: endpointul public este URL-ul `r2.dev` al bucketului** (`https://pub-<id>.r2.dev`), **nu** un custom domain și fără nicio schimbare DNS. Mihai a acceptat explicit avertismentul Cloudflare că `r2.dev` este destinat uzului neproductiv și este limitat ca rată; volumul v1 este de câteva preluări pe săptămână. Consecințe implementate: orice `429` sau eșec de acces la `r2.dev` (la verificarea dinainte de Meta ori la verificarea `404` după ștergere) este **fail-closed cu alertă Telegram**, fără fallback tăcut la alt host, alt bucket sau upload alternativ, iar încercarea se termină `failed` înainte de orice apel Meta. Mihai activează accesul public `r2.dev` și creează bucketul/tokenul **la gate-ul de deploy**; în cod există doar placeholder-e de env/Secret (`POSTER_R2_ENDPOINT`, `POSTER_R2_PUBLIC_BASE_URL`, fișierele cheilor), iar singurul identificator fix este numele aprobat al bucketului. Nume de obiect aleatorii (256 biți) imposibil de ghicit, sub prefixul `ig-temp/`, fără index/listare publică, `Cache-Control: no-store`, verificare GET public a hash-ului SHA-256 al octeților originali și test că `GET` public după ștergere este `404`. URL-ul este public, deci numele negăsibil **nu îl face privat**. Referință: [R2 public buckets](https://developers.cloudflare.com/r2/buckets/public-buckets/).
- Încarcă **numai după callback-ul valid** și după reverificarea Git/hash/slot (încărcarea pe URL public este ea însăși expunere); reverifică din nou imediat înainte de crearea containerului. După ce Instagram confirmă că a preluat media (`status_code=FINISHED` și `media_publish` reușit, ori containerul citit ca `PUBLISHED`), apelează **imediat** `DeleteObject` și verifică `404` prin `r2.dev`; nu așteaptă 24 h. Dacă Meta respinge definitiv (4xx non-tranzitoriu, container `ERROR`/`EXPIRED`) sau reverificarea eșuează înainte de container, șterge imediat (un eșec al verificării `404` este alertat). Dacă ingestia/publicarea rămâne ambiguă — inclusiv container încă `IN_PROGRESS` după polling, răspuns ambiguu, încercare întreruptă de un crash după upload sau obiect necunoscut ledgerului (ex. după restaurarea unui ledger vechi) — Meta ar putea încă descărca URL-ul: **nu se șterge automat**, nu se retrimite, încercarea devine `outcome_unknown` și obiectul `retained_ambiguous`. Politică de retenție mărginită: alertă Telegram repetată (cel mult o dată la 6 h) cu numărul de obiecte publice păstrate și timpul rămas; după reconcilierea manuală (`reconcile-draft` → `published`/`failed`) obiectul se șterge la următorul poll; altfel se șterge automat, cu alertă, după `POSTER_R2_AMBIGUOUS_MAX_AGE_SECONDS` de la upload (implicit 25 h, interval 24 h 10 min–48 h — peste durata de viață de 24 h a containerului Instagram, deci nu mai poate fi descărcat pentru acel container). Curățarea rulează **numai după o reconciliere completă reușită** `poster-results`/ledger în procesul curent (și `r2-sweep` aplică aceeași poartă); cât timp serviciul este fail-closed sau Git indisponibil, curățarea este suspendată și se alertează periodic. `DeleteObject` elimină obiectul din bucket; nu retrage copiile deja preluate de Meta și nu garantează invalidarea vreunui cache — verificarea `404` constată doar starea URL-ului `r2.dev` în acel moment. O regulă lifecycle R2 opțională nu este mecanismul de ștergere: Cloudflare poate elimina obiectul cu până la circa 24 h **după** expirare. Referințe: [Instagram container status](https://developers.facebook.com/documentation/instagram-platform/content-publishing), [R2 Object Lifecycles](https://developers.cloudflare.com/r2/buckets/object-lifecycles/).
- Nu punem în URL tokenuri Meta/R2, nu logăm URL-uri semnate, și validăm dimensiune/tip/durată/limită API înainte de upload; păstrăm hash-ul local și mappingul temporar în ledger.

## Secrete și izolare Kubernetes

- `marketing-poster` într-un namespace distinct, Pod `runAsNonRoot` și Pod Security `restricted`: filesystem root read-only, privilegii eliminate, fără privilege escalation, `seccompProfile: RuntimeDefault`, volume temporare limitate, PVC separat numai pentru ledger și cache-ul Git (nu PVC-ul agentului). `automountServiceAccountToken: false`; nu are nevoie de Kubernetes API sau Service/Ingress.
- `default-deny` ingress/egress; numai destinații publice internet (GitHub SSH, Graph/rupload Meta, Telegram Bot API, endpointul S3 R2 al contului și URL-ul `r2.dev` al bucketului) și rezoluție DNS externă, **fără DNS/Service IP de cluster, LAN, IP-uri de host ori rută spre Pod-ul marketing-agent**. Kubernetes NetworkPolicy standard selectează IP/CIDR și port, nu hostname: exclude explicit RFC1918, link-local, CGNAT, IP-urile cluster/Service/Pod și host; testează din Pod către nod, Service VIP și marketing-agent, plus control pozitiv internet/DNS. Dacă DNS public sau IP-urile dinamice nu pot fi utilizate sigur fără excepție spre cluster/LAN, oprește rollout-ul și adu o nouă propunere, nu slăbi politica în tăcere. Policy și Deployment în aceeași revizie GitOps, cu Secretul absent până la verificarea izolării/politicilor.
- Secrete imperativ create de Mihai în Kubernetes la deploy, **niciodată în Git/chat/imagine/NAS**: token system user Meta pentru `focalabs-poster` și identități Page/IG verificate, token bot nou + allowlist ID, deploy key GitHub distinctă (posterul necesită write pentru branchul `poster-results`), cheile R2 **bucket-scoped** descrise mai sus. Montare individuală numai în poster; `marketing-agent` nu le primește. Tokenul system user este tratat drept revocabil/rotabil chiar dacă este emis fără expirare programată; revocarea se verifică prin citirea accesului, fără afișarea valorilor.
- Un deploy key GitHub **cu write** are acces la întregul repo, la toate branchurile accesibile, nu doar `poster-results/published/`; `main` din `focalabs-marketing` **nu este protejat** (decizia utilizatorului). Restricția „posterul scrie doar `published/` pe `poster-results`” este o regulă de aplicație și test, **nu ACL GitHub**. Cheia agentului rămâne diferită și nu se reutilizează. Compromiterea posterului ar putea modifica și `main`: **Mihai a acceptat explicit acest risc rezidual la 2026-12-02** (repo `main` neprotejat, cheie deploy write cu acces tehnic la întregul repo). Atenuări în cod, nu ACL: singurul ref împins este constanta `refs/heads/poster-results`, fără `+`/force; fiecare commit are ca unic părinte capul curent al `poster-results` și modifică exact `published/<draft_id>.json` (verificat cu `diff-tree` înainte de push); read-back al blobului după push. Posterul nu folosește `published/` ca dovadă de aprobare; comparația cu ledgerul rămâne obligatorie. Referință: [GitHub deploy keys](https://docs.github.com/en/authentication/connecting-to-github-with-ssh/managing-deploy-keys).

## Git, trasabilitate și jurnal

- **Fără PR-uri sau merge-uri pentru fiecare rezultat.** Branchul `poster-results` se inițializează o singură dată din `main` (de către Mihai sau la bootstrapul autorizat) și nu primește merge-uri de drafturi. Posterul citește `origin/main` pentru intrări, citește `origin/poster-results` pentru rezultate și face commit/push **numai** la `refs/heads/poster-results` pentru exact `published/<draft_id>.json`; verifică `git diff --name-only` înainte de push și face read-back al blobului/hash-ului și al branchului după push. Fără force-push; la non-fast-forward reface fetch și integrează numai propriul fișier dacă nu există conflict, altfel fail-closed și reconciliere. Nu rescrie un `published` confirmat cu `failed`; stările ambigue sau eșecurile se actualizează numai după verificarea ledgerului și a obiectului Meta, cu istoricul păstrat în audit. Agentul citește `published/` direct din `poster-results`, fără PR sau merge. Branchul nu este dovada aprobării; ledgerul, callback-ul valid și read-back-ul Meta rămân sursele independente. La deploy verifică existența/accesul efectiv la branch: `gh repo view` din identitatea botului homelab a întors `Could not resolve to a Repository`; nu pot distinge lipsa de acces de alte cauze și nu pretind aici că branchul există.
- Audit local durabil pe PVC: timestamp UTC, ID eveniment, actor/ID Telegram (fără token), `draft_id`, hash, source commit, ID mesaj/card/nonce hash, verificări, apel/response Meta sanitizat, ID/permalink rezultat și revizie Git a `poster-results`. Mesaje primite, respingeri, carduri invalidate, erori, încercări duplicate și reconciliere sunt evenimente distincte. Fără conținut de secrete sau corpuri de răspuns API. Log structurat, rotație/retention și export de diagnostic numai fără credențiale. **Pentru v1, fără copie separată de PVC:** ledgerul se ține pe un `local-path` PVC plasat pe discul VM 301, inclus în backupul nocturn al VM-ului la PBS; confirmă PV path/placement, starea jobului, snapshotul și un restore de probă înainte de producție. PBS API a listat 6 snapshoturi ale `vm/301` în namespace `homelab`, ultimul la 2026-12-02 02:02:12 UTC **fără rezultat de verificare consemnat**; existența backupului nu demonstrează integritatea/restore-ul sau că viitorul PVC va fi inclus. Un restore poate pierde până la o zi de evenimente: dacă ledgerul lipsește/e corupt ori revine la o copie veche, posterul intră în **fail-closed global**: nu generează carduri noi și nu face publish până la reconcilierea read-only cu `published/` din `poster-results`, mesajele Telegram și ID-urile/istoricul Meta, apoi decizia explicită de recuperare a lui Mihai. Un rezultat Meta ambiguu blochează acel `draft_id` și cere reconciliere manuală. Un restore nu resetează gardul de deduplicare; nu șterge/alteră backupuri PBS.
- Poarta de pornire: niciun callback Telegram (pentru niciun draft) nu este procesat și nicio curățare R2 nu rulează până la **prima verificare completă reușită** a întregului `poster-results/published/` față de ledger în procesul curent; un poll Git eșuat lasă serviciul în sincronizare (callback refuzat fără consum, actualizările rămân în coadă). Pentru fiecare rezultat se compară tuplul complet `ledger_id` (al ledgerului sau, pentru importuri, al originii), `attempt_id`, `draft_id`, `content_sha256`, `platform`, `format`, `source_commit`, `state` (plus `meta_id` la stări egale); orice câmp diferit sau o fază incompatibilă (ex. încercare locală `publishing`/`outcome_unknown` față de rezultat `published`, ori încercare dry-run) ⇒ fail-closed global. Singura diferență de stare acceptată este rescrierea în curs a unui `outcome_unknown` reconciliat manual. Dacă `poster-results` avansează între poll și publicare, verificarea completă se repetă imediat înainte de primul apel Meta.
- Instagram: un `media_publish` care întoarce ID împreună cu `config_issue` nevid (ex. `CAPTION_NOT_ATTACHED`) sau un status de atașare a caption-ului diferit de succes dovedește o publicare, dar nu caption-ul aprobat: ID-ul se păstrează, starea devine `outcome_unknown` (draft blocat, alertă, fără retry), iar media temporară se șterge pentru că ingestia este confirmată. Semantica exactă a acestor câmpuri se reverifică în documentația Meta la gate-ul Meta.
- Detectare implementată: ledger lipsă/corupt/schemă străină ⇒ serviciul **refuză să pornească** (nu creează niciodată ledgerul implicit; `init-ledger --confirm-new-ledger` este acțiune explicită). Fiecare rezultat de pe `poster-results` conține `attempt_id`/`ledger_id`; un rezultat necunoscut ledgerului, o încercare locală încă „în zbor” contrazisă de rezultat, un branch `main`/`poster-results` rescris ori un callback al lui Mihai cu nonce necunoscut ⇒ fail-closed global și invalidarea cardurilor. La repornire, o încercare `approval_received` devine `failed` (Meta neapelat), iar una `publishing` devine `outcome_unknown` și blochează draftul. Recuperare: `import-results` (read-only din `poster-results`), apoi `clear-fail-closed --reason ...`; `reconcile-draft` pentru `outcome_unknown` după verificarea în Meta.

## Teste și gate-uri de lansare

1. Teste unitare pentru schema reală `drafts/README.md` și exemplele existente, hash byte-for-byte, schimbări text/media/meta/platformă, symlink/traversal, revizii concurente, **două callbackuri concurente pentru versiuni diferite ale aceluiași `draft_id` (maxim un publish)**, callback fals/duplicat/expirat, replay, fail-closed și lipsa scrierilor în afara `published/` pe `poster-results`.
2. Integrare **dry-run** fără credențiale Meta: poll, trimite cardul/media exactă la botul separat, apasă butoanele cu ID permis/nepermis, verifică anulare la commit nou și hash schimbat, reconectare după restart, **restore din backupul VM 301 cu ledger vechi/lipsă/corupt și rezultat Meta ambiguu (fail-closed până la reconcilierea cu `poster-results`)** și **zero** requesturi Meta de mutație. Teste branch inițializare, push fără force și read-back, conflicte, rezultat vizibil agentului fără merge, plus egress negativ și politici CNI din Pod, probe pozitive numai la destinațiile publice necesare.
3. După „da” explicit pentru test Meta: Facebook Page API `published=false`, ideal pe `/{page-id}/photos` pentru o imagine de test, ori `/{page-id}/feed` dacă formatul ales o permite; confirmă prin read-back ID-ul, `is_published=false`/vizibilitatea din cont cu și fără rol și că nu apare public. Este **un obiect real Meta nepublicat**, nu dry-run; niciodată nu îl transformă automat în public și eliminarea lui cere decizie separată. Referințe: [Page posts](https://developers.facebook.com/documentation/pages-api/posts), [unpublished Page photos](https://developers.facebook.com/docs/graph-api/reference/page/photos/).
4. **Development mode nu este mediu public de producție:** Meta afirmă că datele create în Development mode (inclusiv postări de test) sunt vizibile numai utilizatorilor cu rol în app, **dar devin vizibile celor fără rol când aplicația trece în Live**. La Live, permisiunile pentru utilizatori fără rol pot necesita App Review/Advanced Access, în funcție de tipul app și permisiuni. Înainte de orice lansare publică, Mihai verifică app type/roluri, eligibilitatea și aprobarea permisiunilor în dashboard-ul Meta, trece app în Live, re-verifică vizibilitatea și tratează toate obiectele de test drept potențial publice după switch. Niciun test „a fost creat” nu dovedește că publicul îl vede. Referință oficială: [Meta App Modes](https://developers.facebook.com/documentation/development/build-and-test/app-modes).
5. Teste autorizate cap-la-cap pe ambele platforme, inclusiv Instagram imagine (URL public temporar, `DeleteObject` imediat după confirmarea ingestiei, apoi GET public `404`), Reel prin `rupload`, link/ID real, lipsa duplicate, rezultat în `poster-results` și citirea lui de către agent fără merge; fiecare postare publică individuală cere aprobarea lui Mihai prin buton. La incident, dezactivează posterul/rotirea tokenului bot/Meta după plan aprobat; nu șterge PVC ori date fără aprobare.

## Plan de implementare, după aprobarea acestei specificații

1. Confirmă accesul efectiv la repo-ul privat și branchul `poster-results` cu identitățile dedicate, contractul real `drafts/README.md`, poziționarea ledgerului pe discul VM 301 și gate-ul de restaurare/reconciliere. Revizuiește permisiunile repo și riscul cheii deploy write asupra `main` neprotejat; nu creează branch/chei până la aprobarea distinctă de acces. Confirmă ID-urile/rolurile Meta fără expunerea tokenului.
2. Claude Code pe `coder-01` implementează **codul Python mic**, teste, mock Meta/Telegram și schema de audit, pe branch `agent/*` și PR **separat în homelab**; Hermes verifică contractul/securitatea. Nu folosește credențiale reale în coding agent. Prima probă este dry-run, fără publicare.
3. PR GitOps separat: namespace, NetworkPolicy, PVC/Deployment și image pin amd64 sau imagine multi-arch, fără Secret în Git. Build local al imaginii, import pe nodul țintă, verificare digest/identitate și health; ArgoCD aplică după merge făcut de Mihai. Plan de rollback: revert PR/oprire Deployment, păstrare ledger/PVC și revocare credențiale de Mihai, fără ștergere de backup.
4. Mihai creează botul nou, identitățile/permisiunile Meta, bucketul `focalabs-poster-ig-temp` cu acces public `r2.dev`, tokenul R2 **Object Read & Write limitat la acel bucket** și secretele Kubernetes imperativ **numai** la gate-ul de deploy; nu este necesar custom domain/DNS. Hermes verifică prezența/cheile/metadatele fără a afișa valori. Rulează dry-run, audit, invalidare card, CNI izolarea, backup/reconciliere și ștergerea R2, apoi cere un „da” separat pentru obiectul Facebook nepublicat. Publicarea reală rămâne închisă până la verificarea Live mode și acordul lui Mihai.

**Decizii primite pentru v1 (2026-12-02):** rezultate direct pe `poster-results` din `mihai7785/focalabs-marketing`, numai `published/<draft_id>.json`, fără PR/merge per postare; drafturile se citesc din `main`, rezultatele din `poster-results`. Riscul cheii deploy write cu acces tehnic la întregul repo (`main` neprotejat) este **acceptat explicit**. Ledger pe un viitor PVC `local-path` pe discul VM 301; backupul nocturn PBS al VM-ului este suficient pentru v1, fără copie PVC separată; fail-closed și reconciliere manuală după ledger vechi/lipsă sau răspuns extern ambiguu. Numai Facebook feed imagine, Instagram feed imagine JPEG și Instagram Reel MP4 (PNG pentru Instagram respins). Imagini Instagram prin bucketul temporar `focalabs-poster-ig-temp`, token S3 Object Read & Write limitat la el și URL-ul public `r2.dev` (avertismentul non-producție/rate-limit acceptat; 429 ⇒ fail-closed + alertă), ștergere imediată după confirmarea preluării. **Gate-uri externe rămase:** botul Telegram nou și allowlist-ul, deploy key-ul write și branchul `poster-results`, PVC-ul pe VM 301 și testul de restore, bucketul/tokenul R2 și accesul `r2.dev`, identitățile/tokenul Meta, PR-ul GitOps (namespace, NetworkPolicy, Deployment, digest imagine), apoi testul Facebook nepublicat și Live mode — fiecare cu „da” separat.
