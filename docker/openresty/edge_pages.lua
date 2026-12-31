-- The words of the pages the edge writes itself, and which language a country reads. English is complete; every other language has the
-- pages a visitor really meets, and `other` for the rest. The texts are plain: no markup, no product name.
local M = {}

M.TEXTS = {
    en = {
        [400] = {"Bad request", "The request could not be understood."}, [403] = {"Access denied", "This request was not allowed."},
        [404] = {"Not found", "There is nothing at this address."}, [405] = {"Method not allowed", "This address does not accept that request method."},
        [408] = {"Request timeout", "The request took too long to arrive. Try again."}, [413] = {"Request too large", "The request is larger than this site accepts."},
        [414] = {"Address too long", "The address in the request is too long."}, [421] = {"Unknown site", "This address is not served here."},
        [429] = {"Too many requests", "Too many requests were sent. Wait a moment and try again."}, [431] = {"Request headers too large", "The request headers are larger than this site accepts."},
        [500] = {"Something went wrong", "The request could not be completed. Try again shortly."}, [502] = {"Site unavailable", "The site could not be reached. Try again shortly."},
        [503] = {"Temporarily unavailable", "This site cannot answer right now. Try again shortly."}, [504] = {"Site did not answer", "The site took too long to answer. Try again shortly."},
        other = {"Request not completed", "The request could not be completed."},
        mistake = "If you think this is a mistake, send the reference below to the site owner.", repeated = "If it keeps happening, send the reference below to the site owner.",
        address = "Your IP address", time = "Time", reference = "Reference",
        check = "Browser check", wait = "Please be patient", checking = "We are checking your browser. This takes a few seconds, and the page continues on its own.",
        confirming = "Confirming with the site.", done = "Done. Opening the site.", progress = "Progress of the check", failed = "The check did not finish", retry = "Try again",
        refused = "The site did not accept the check. Choose Try again to start a new one.",
        unreachable = "The check could not reach the site. Check your connection, then choose Try again.",
        slow = "This is taking longer than it should. Choose Try again to start a new check.",
        not_kept = "Your browser did not keep the result of the check, so the site asked again. Allow cookies for this site, then choose Try again.",
        cookies = "This check needs cookies. Allow cookies for this site, then choose Try again.",
        script = "JavaScript is needed", script_text = "This site is handling a flood of requests and needs JavaScript to confirm that a person is visiting. Turn JavaScript on and reload, or contact the site owner.",
    },
    de = {
        [403] = {"Zugriff verweigert", "Diese Anfrage wurde nicht zugelassen."}, [421] = {"Unbekannte Website", "Diese Adresse wird hier nicht bereitgestellt."},
        [429] = {"Zu viele Anfragen", "Es wurden zu viele Anfragen gesendet. Warten Sie einen Moment und versuchen Sie es erneut."},
        [500] = {"Etwas ist schiefgelaufen", "Die Anfrage konnte nicht abgeschlossen werden. Versuchen Sie es in Kürze erneut."},
        [502] = {"Website nicht erreichbar", "Die Website konnte nicht erreicht werden. Versuchen Sie es in Kürze erneut."},
        [503] = {"Vorübergehend nicht verfügbar", "Diese Website kann gerade nicht antworten. Versuchen Sie es in Kürze erneut."},
        [504] = {"Website antwortet nicht", "Die Website hat zu lange für eine Antwort gebraucht. Versuchen Sie es in Kürze erneut."},
        other = {"Anfrage nicht abgeschlossen", "Die Anfrage konnte nicht abgeschlossen werden."},
        mistake = "Wenn Sie das für einen Fehler halten, senden Sie die Referenz unten an den Betreiber der Website.", repeated = "Wenn es weiterhin passiert, senden Sie die Referenz unten an den Betreiber der Website.",
        address = "Ihre IP-Adresse", time = "Zeit", reference = "Referenz",
        check = "Browserprüfung", wait = "Bitte haben Sie Geduld", checking = "Wir prüfen Ihren Browser. Das dauert einige Sekunden, danach geht es automatisch weiter.",
        confirming = "Die Website bestätigt die Prüfung.", done = "Fertig. Die Website wird geöffnet.", progress = "Fortschritt der Prüfung", failed = "Die Prüfung wurde nicht abgeschlossen", retry = "Erneut versuchen",
        refused = "Die Website hat die Prüfung nicht akzeptiert. Wählen Sie „Erneut versuchen“, um eine neue zu starten.",
        unreachable = "Die Prüfung konnte die Website nicht erreichen. Prüfen Sie Ihre Verbindung und wählen Sie dann „Erneut versuchen“.",
        slow = "Das dauert länger als erwartet. Wählen Sie „Erneut versuchen“, um eine neue Prüfung zu starten.",
        not_kept = "Ihr Browser hat das Ergebnis der Prüfung nicht gespeichert, deshalb hat die Website erneut gefragt. Erlauben Sie Cookies für diese Website und wählen Sie dann „Erneut versuchen“.",
        cookies = "Diese Prüfung braucht Cookies. Erlauben Sie Cookies für diese Website und wählen Sie dann „Erneut versuchen“.",
        script = "JavaScript wird benötigt", script_text = "Diese Website erhält gerade sehr viele Anfragen und braucht JavaScript, um zu bestätigen, dass ein Mensch sie besucht. Aktivieren Sie JavaScript und laden Sie die Seite neu, oder wenden Sie sich an den Betreiber.",
    },
    fr = {
        [403] = {"Accès refusé", "Cette requête n'a pas été autorisée."}, [421] = {"Site inconnu", "Cette adresse n'est pas desservie ici."},
        [429] = {"Trop de requêtes", "Trop de requêtes ont été envoyées. Patientez un instant, puis réessayez."},
        [500] = {"Une erreur est survenue", "La requête n'a pas pu aboutir. Réessayez dans un instant."},
        [502] = {"Site indisponible", "Le site n'a pas pu être joint. Réessayez dans un instant."},
        [503] = {"Temporairement indisponible", "Ce site ne peut pas répondre pour le moment. Réessayez dans un instant."},
        [504] = {"Le site n'a pas répondu", "Le site a mis trop de temps à répondre. Réessayez dans un instant."},
        other = {"Requête non aboutie", "La requête n'a pas pu aboutir."},
        mistake = "Si vous pensez qu'il s'agit d'une erreur, envoyez la référence ci-dessous au propriétaire du site.", repeated = "Si le problème persiste, envoyez la référence ci-dessous au propriétaire du site.",
        address = "Votre adresse IP", time = "Heure", reference = "Référence",
        check = "Vérification du navigateur", wait = "Merci de patienter", checking = "Nous vérifions votre navigateur. Cela prend quelques secondes, puis la page continue d'elle-même.",
        confirming = "Confirmation auprès du site.", done = "Terminé. Ouverture du site.", progress = "Progression de la vérification", failed = "La vérification n'a pas abouti", retry = "Réessayer",
        refused = "Le site n'a pas accepté la vérification. Choisissez « Réessayer » pour en lancer une nouvelle.",
        unreachable = "La vérification n'a pas pu joindre le site. Vérifiez votre connexion, puis choisissez « Réessayer ».",
        slow = "Cela prend plus de temps que prévu. Choisissez « Réessayer » pour lancer une nouvelle vérification.",
        not_kept = "Votre navigateur n'a pas conservé le résultat de la vérification, le site l'a donc redemandée. Autorisez les cookies pour ce site, puis choisissez « Réessayer ».",
        cookies = "Cette vérification a besoin des cookies. Autorisez les cookies pour ce site, puis choisissez « Réessayer ».",
        script = "JavaScript est nécessaire", script_text = "Ce site reçoit un très grand nombre de requêtes et a besoin de JavaScript pour confirmer qu'une personne le visite. Activez JavaScript et rechargez la page, ou contactez le propriétaire du site.",
    },
    es = {
        [403] = {"Acceso denegado", "Esta solicitud no está permitida."}, [421] = {"Sitio desconocido", "Esta dirección no se sirve aquí."},
        [429] = {"Demasiadas solicitudes", "Se han enviado demasiadas solicitudes. Espere un momento e inténtelo de nuevo."},
        [500] = {"Algo ha fallado", "No se pudo completar la solicitud. Inténtelo de nuevo en breve."},
        [502] = {"Sitio no disponible", "No se pudo conectar con el sitio. Inténtelo de nuevo en breve."},
        [503] = {"No disponible temporalmente", "Este sitio no puede responder en este momento. Inténtelo de nuevo en breve."},
        [504] = {"El sitio no respondió", "El sitio tardó demasiado en responder. Inténtelo de nuevo en breve."},
        other = {"Solicitud no completada", "No se pudo completar la solicitud."},
        mistake = "Si cree que se trata de un error, envíe la referencia de abajo al propietario del sitio.", repeated = "Si sigue ocurriendo, envíe la referencia de abajo al propietario del sitio.",
        address = "Su dirección IP", time = "Hora", reference = "Referencia",
        check = "Comprobación del navegador", wait = "Un poco de paciencia, por favor", checking = "Estamos comprobando su navegador. Tarda unos segundos y la página continúa sola.",
        confirming = "Confirmando con el sitio.", done = "Listo. Abriendo el sitio.", progress = "Progreso de la comprobación", failed = "La comprobación no terminó", retry = "Reintentar",
        refused = "El sitio no aceptó la comprobación. Elija «Reintentar» para iniciar otra.",
        unreachable = "La comprobación no pudo conectar con el sitio. Revise su conexión y elija «Reintentar».",
        slow = "Está tardando más de lo debido. Elija «Reintentar» para iniciar otra comprobación.",
        not_kept = "Su navegador no guardó el resultado de la comprobación, por eso el sitio volvió a pedirla. Permita las cookies de este sitio y elija «Reintentar».",
        cookies = "Esta comprobación necesita cookies. Permita las cookies de este sitio y elija «Reintentar».",
        script = "Se necesita JavaScript", script_text = "Este sitio está recibiendo muchísimas solicitudes y necesita JavaScript para confirmar que lo visita una persona. Active JavaScript y recargue la página, o contacte con el propietario del sitio.",
    },
    pt = {
        [403] = {"Acesso negado", "Este pedido não foi permitido."}, [421] = {"Site desconhecido", "Este endereço não é servido aqui."},
        [429] = {"Demasiados pedidos", "Foram enviados demasiados pedidos. Aguarde um momento e tente novamente."},
        [500] = {"Algo correu mal", "Não foi possível concluir o pedido. Tente novamente em breve."},
        [502] = {"Site indisponível", "Não foi possível contactar o site. Tente novamente em breve."},
        [503] = {"Temporariamente indisponível", "Este site não pode responder neste momento. Tente novamente em breve."},
        [504] = {"O site não respondeu", "O site demorou demasiado a responder. Tente novamente em breve."},
        other = {"Pedido não concluído", "Não foi possível concluir o pedido."},
        mistake = "Se acha que se trata de um erro, envie a referência abaixo ao proprietário do site.", repeated = "Se continuar a acontecer, envie a referência abaixo ao proprietário do site.",
        address = "O seu endereço IP", time = "Hora", reference = "Referência",
        check = "Verificação do navegador", wait = "Aguarde um momento, por favor", checking = "Estamos a verificar o seu navegador. Demora alguns segundos e a página continua sozinha.",
        confirming = "A confirmar com o site.", done = "Concluído. A abrir o site.", progress = "Progresso da verificação", failed = "A verificação não terminou", retry = "Tentar novamente",
        refused = "O site não aceitou a verificação. Escolha “Tentar novamente” para iniciar outra.",
        unreachable = "A verificação não conseguiu contactar o site. Verifique a sua ligação e escolha “Tentar novamente”.",
        slow = "Está a demorar mais do que devia. Escolha “Tentar novamente” para iniciar outra verificação.",
        not_kept = "O seu navegador não guardou o resultado da verificação, por isso o site voltou a pedi-la. Permita cookies para este site e escolha “Tentar novamente”.",
        cookies = "Esta verificação precisa de cookies. Permita cookies para este site e escolha “Tentar novamente”.",
        script = "É necessário JavaScript", script_text = "Este site está a receber muitos pedidos e precisa de JavaScript para confirmar que é uma pessoa a visitá-lo. Ative o JavaScript e recarregue a página, ou contacte o proprietário do site.",
    },
    it = {
        [403] = {"Accesso negato", "Questa richiesta non è consentita."}, [421] = {"Sito sconosciuto", "Questo indirizzo non è servito qui."},
        [429] = {"Troppe richieste", "Sono state inviate troppe richieste. Attenda un momento e riprovi."},
        [500] = {"Qualcosa è andato storto", "Non è stato possibile completare la richiesta. Riprovi tra poco."},
        [502] = {"Sito non disponibile", "Non è stato possibile raggiungere il sito. Riprovi tra poco."},
        [503] = {"Temporaneamente non disponibile", "Questo sito al momento non può rispondere. Riprovi tra poco."},
        [504] = {"Il sito non ha risposto", "Il sito ha impiegato troppo tempo a rispondere. Riprovi tra poco."},
        other = {"Richiesta non completata", "Non è stato possibile completare la richiesta."},
        mistake = "Se pensa che sia un errore, invii il riferimento qui sotto al proprietario del sito.", repeated = "Se continua a succedere, invii il riferimento qui sotto al proprietario del sito.",
        address = "Il suo indirizzo IP", time = "Ora", reference = "Riferimento",
        check = "Verifica del browser", wait = "Un attimo di pazienza", checking = "Stiamo verificando il suo browser. Bastano pochi secondi, poi la pagina prosegue da sola.",
        confirming = "Conferma con il sito in corso.", done = "Fatto. Apertura del sito.", progress = "Avanzamento della verifica", failed = "La verifica non è terminata", retry = "Riprova",
        refused = "Il sito non ha accettato la verifica. Scelga «Riprova» per avviarne una nuova.",
        unreachable = "La verifica non ha potuto raggiungere il sito. Controlli la connessione, poi scelga «Riprova».",
        slow = "Sta richiedendo più tempo del dovuto. Scelga «Riprova» per avviare una nuova verifica.",
        not_kept = "Il browser non ha conservato il risultato della verifica, quindi il sito l'ha richiesta di nuovo. Consenta i cookie per questo sito, poi scelga «Riprova».",
        cookies = "Questa verifica richiede i cookie. Consenta i cookie per questo sito, poi scelga «Riprova».",
        script = "È necessario JavaScript", script_text = "Questo sito sta ricevendo moltissime richieste e ha bisogno di JavaScript per confermare che a visitarlo sia una persona. Attivi JavaScript e ricarichi la pagina, oppure contatti il proprietario del sito.",
    },
    nl = {
        [403] = {"Toegang geweigerd", "Dit verzoek is niet toegestaan."}, [421] = {"Onbekende site", "Dit adres wordt hier niet aangeboden."},
        [429] = {"Te veel verzoeken", "Er zijn te veel verzoeken verstuurd. Wacht even en probeer het opnieuw."},
        [500] = {"Er ging iets mis", "Het verzoek kon niet worden voltooid. Probeer het straks opnieuw."},
        [502] = {"Site niet beschikbaar", "De site kon niet worden bereikt. Probeer het straks opnieuw."},
        [503] = {"Tijdelijk niet beschikbaar", "Deze site kan nu niet antwoorden. Probeer het straks opnieuw."},
        [504] = {"Site antwoordde niet", "Het duurde te lang voordat de site antwoordde. Probeer het straks opnieuw."},
        other = {"Verzoek niet voltooid", "Het verzoek kon niet worden voltooid."},
        mistake = "Denkt u dat dit een vergissing is? Stuur dan de referentie hieronder naar de eigenaar van de site.", repeated = "Blijft het gebeuren? Stuur dan de referentie hieronder naar de eigenaar van de site.",
        address = "Uw IP-adres", time = "Tijd", reference = "Referentie",
        check = "Browsercontrole", wait = "Even geduld alstublieft", checking = "We controleren uw browser. Dit duurt een paar seconden, daarna gaat de pagina vanzelf verder.",
        confirming = "De site bevestigt de controle.", done = "Klaar. De site wordt geopend.", progress = "Voortgang van de controle", failed = "De controle is niet voltooid", retry = "Opnieuw proberen",
        refused = "De site heeft de controle niet geaccepteerd. Kies ‘Opnieuw proberen’ om een nieuwe te starten.",
        unreachable = "De controle kon de site niet bereiken. Controleer uw verbinding en kies dan ‘Opnieuw proberen’.",
        slow = "Dit duurt langer dan zou moeten. Kies ‘Opnieuw proberen’ om een nieuwe controle te starten.",
        not_kept = "Uw browser heeft het resultaat van de controle niet bewaard, dus vroeg de site er opnieuw om. Sta cookies toe voor deze site en kies dan ‘Opnieuw proberen’.",
        cookies = "Deze controle heeft cookies nodig. Sta cookies toe voor deze site en kies dan ‘Opnieuw proberen’.",
        script = "JavaScript is nodig", script_text = "Deze site krijgt heel veel verzoeken en heeft JavaScript nodig om te bevestigen dat een mens de site bezoekt. Zet JavaScript aan en laad de pagina opnieuw, of neem contact op met de eigenaar van de site.",
    },
    pl = {
        [403] = {"Odmowa dostępu", "To żądanie nie jest dozwolone."}, [421] = {"Nieznana witryna", "Ten adres nie jest tutaj obsługiwany."},
        [429] = {"Zbyt wiele żądań", "Wysłano zbyt wiele żądań. Poczekaj chwilę i spróbuj ponownie."},
        [500] = {"Coś poszło nie tak", "Nie udało się zrealizować żądania. Spróbuj ponownie za chwilę."},
        [502] = {"Witryna niedostępna", "Nie udało się połączyć z witryną. Spróbuj ponownie za chwilę."},
        [503] = {"Chwilowo niedostępna", "Ta witryna nie może teraz odpowiedzieć. Spróbuj ponownie za chwilę."},
        [504] = {"Witryna nie odpowiedziała", "Witryna zbyt długo nie odpowiadała. Spróbuj ponownie za chwilę."},
        other = {"Żądanie niezrealizowane", "Nie udało się zrealizować żądania."},
        mistake = "Jeśli to pomyłka, wyślij poniższy numer referencyjny właścicielowi witryny.", repeated = "Jeśli problem się powtarza, wyślij poniższy numer referencyjny właścicielowi witryny.",
        address = "Twój adres IP", time = "Czas", reference = "Numer referencyjny",
        check = "Sprawdzanie przeglądarki", wait = "Prosimy o cierpliwość", checking = "Sprawdzamy Twoją przeglądarkę. To potrwa kilka sekund, a strona przejdzie dalej sama.",
        confirming = "Potwierdzanie w witrynie.", done = "Gotowe. Otwieranie witryny.", progress = "Postęp sprawdzania", failed = "Sprawdzanie nie zostało ukończone", retry = "Spróbuj ponownie",
        refused = "Witryna nie zaakceptowała sprawdzenia. Wybierz „Spróbuj ponownie”, aby rozpocząć nowe.",
        unreachable = "Nie udało się połączyć z witryną. Sprawdź połączenie, a potem wybierz „Spróbuj ponownie”.",
        slow = "To trwa dłużej, niż powinno. Wybierz „Spróbuj ponownie”, aby rozpocząć nowe sprawdzanie.",
        not_kept = "Przeglądarka nie zapisała wyniku sprawdzenia, więc witryna poprosiła o nie ponownie. Zezwól tej witrynie na pliki cookie, a potem wybierz „Spróbuj ponownie”.",
        cookies = "To sprawdzenie wymaga plików cookie. Zezwól na nie tej witrynie, a potem wybierz „Spróbuj ponownie”.",
        script = "Potrzebny jest JavaScript", script_text = "Ta witryna otrzymuje bardzo wiele żądań i potrzebuje JavaScriptu, aby potwierdzić, że odwiedza ją człowiek. Włącz JavaScript i odśwież stronę albo skontaktuj się z właścicielem witryny.",
    },
    tr = {
        [403] = {"Erişim reddedildi", "Bu isteğe izin verilmedi."}, [421] = {"Bilinmeyen site", "Bu adres burada sunulmuyor."},
        [429] = {"Çok fazla istek", "Çok fazla istek gönderildi. Biraz bekleyip yeniden deneyin."},
        [500] = {"Bir sorun oluştu", "İstek tamamlanamadı. Kısa süre sonra yeniden deneyin."},
        [502] = {"Siteye ulaşılamıyor", "Siteye ulaşılamadı. Kısa süre sonra yeniden deneyin."},
        [503] = {"Geçici olarak kullanılamıyor", "Bu site şu anda yanıt veremiyor. Kısa süre sonra yeniden deneyin."},
        [504] = {"Site yanıt vermedi", "Sitenin yanıt vermesi çok uzun sürdü. Kısa süre sonra yeniden deneyin."},
        other = {"İstek tamamlanmadı", "İstek tamamlanamadı."},
        mistake = "Bunun bir hata olduğunu düşünüyorsanız aşağıdaki referansı site sahibine gönderin.", repeated = "Bu durum sürerse aşağıdaki referansı site sahibine gönderin.",
        address = "IP adresiniz", time = "Saat", reference = "Referans",
        check = "Tarayıcı denetimi", wait = "Lütfen bekleyin", checking = "Tarayıcınızı denetliyoruz. Bu birkaç saniye sürer, ardından sayfa kendiliğinden devam eder.",
        confirming = "Site ile doğrulanıyor.", done = "Tamam. Site açılıyor.", progress = "Denetimin ilerlemesi", failed = "Denetim tamamlanmadı", retry = "Yeniden dene",
        refused = "Site denetimi kabul etmedi. Yenisini başlatmak için “Yeniden dene”yi seçin.",
        unreachable = "Denetim siteye ulaşamadı. Bağlantınızı kontrol edip “Yeniden dene”yi seçin.",
        slow = "Bu, olması gerekenden uzun sürüyor. Yeni bir denetim başlatmak için “Yeniden dene”yi seçin.",
        not_kept = "Tarayıcınız denetimin sonucunu saklamadığı için site yeniden sordu. Bu site için çerezlere izin verip “Yeniden dene”yi seçin.",
        cookies = "Bu denetim için çerezler gerekir. Bu site için çerezlere izin verip “Yeniden dene”yi seçin.",
        script = "JavaScript gerekli", script_text = "Bu site çok sayıda istek alıyor ve ziyaretçinin bir insan olduğunu doğrulamak için JavaScript'e ihtiyaç duyuyor. JavaScript'i açıp sayfayı yenileyin veya site sahibiyle iletişime geçin.",
    },
    ru = {
        [403] = {"Доступ запрещён", "Этот запрос не разрешён."}, [421] = {"Неизвестный сайт", "Этот адрес здесь не обслуживается."},
        [429] = {"Слишком много запросов", "Отправлено слишком много запросов. Подождите немного и попробуйте снова."},
        [500] = {"Что-то пошло не так", "Не удалось выполнить запрос. Попробуйте снова чуть позже."},
        [502] = {"Сайт недоступен", "Не удалось связаться с сайтом. Попробуйте снова чуть позже."},
        [503] = {"Временно недоступен", "Сайт сейчас не может ответить. Попробуйте снова чуть позже."},
        [504] = {"Сайт не ответил", "Сайт слишком долго не отвечал. Попробуйте снова чуть позже."},
        other = {"Запрос не выполнен", "Не удалось выполнить запрос."},
        mistake = "Если вы считаете, что это ошибка, отправьте номер обращения ниже владельцу сайта.", repeated = "Если это повторяется, отправьте номер обращения ниже владельцу сайта.",
        address = "Ваш IP-адрес", time = "Время", reference = "Номер обращения",
        check = "Проверка браузера", wait = "Пожалуйста, подождите", checking = "Мы проверяем ваш браузер. Это займёт несколько секунд, затем страница откроется сама.",
        confirming = "Сайт подтверждает проверку.", done = "Готово. Открываем сайт.", progress = "Ход проверки", failed = "Проверка не завершена", retry = "Повторить",
        refused = "Сайт не принял проверку. Нажмите «Повторить», чтобы начать новую.",
        unreachable = "Не удалось связаться с сайтом. Проверьте подключение и нажмите «Повторить».",
        slow = "Это занимает больше времени, чем должно. Нажмите «Повторить», чтобы начать новую проверку.",
        not_kept = "Браузер не сохранил результат проверки, поэтому сайт запросил её снова. Разрешите файлы cookie для этого сайта и нажмите «Повторить».",
        cookies = "Для этой проверки нужны файлы cookie. Разрешите их для этого сайта и нажмите «Повторить».",
        script = "Нужен JavaScript", script_text = "Сайт получает очень много запросов, и ему нужен JavaScript, чтобы убедиться, что его посещает человек. Включите JavaScript и обновите страницу или свяжитесь с владельцем сайта.",
    },
    uk = {
        [403] = {"Доступ заборонено", "Цей запит не дозволено."}, [421] = {"Невідомий сайт", "Ця адреса тут не обслуговується."},
        [429] = {"Забагато запитів", "Надіслано забагато запитів. Зачекайте трохи й спробуйте знову."},
        [500] = {"Щось пішло не так", "Не вдалося виконати запит. Спробуйте знову трохи пізніше."},
        [502] = {"Сайт недоступний", "Не вдалося зв'язатися із сайтом. Спробуйте знову трохи пізніше."},
        [503] = {"Тимчасово недоступний", "Сайт зараз не може відповісти. Спробуйте знову трохи пізніше."},
        [504] = {"Сайт не відповів", "Сайт надто довго не відповідав. Спробуйте знову трохи пізніше."},
        other = {"Запит не виконано", "Не вдалося виконати запит."},
        mistake = "Якщо ви вважаєте, що це помилка, надішліть номер звернення нижче власнику сайту.", repeated = "Якщо це повторюється, надішліть номер звернення нижче власнику сайту.",
        address = "Ваша IP-адреса", time = "Час", reference = "Номер звернення",
        check = "Перевірка браузера", wait = "Будь ласка, зачекайте", checking = "Ми перевіряємо ваш браузер. Це займе кілька секунд, далі сторінка відкриється сама.",
        confirming = "Сайт підтверджує перевірку.", done = "Готово. Відкриваємо сайт.", progress = "Перебіг перевірки", failed = "Перевірку не завершено", retry = "Повторити",
        refused = "Сайт не прийняв перевірку. Натисніть «Повторити», щоб почати нову.",
        unreachable = "Не вдалося зв'язатися із сайтом. Перевірте з'єднання та натисніть «Повторити».",
        slow = "Це триває довше, ніж мало б. Натисніть «Повторити», щоб почати нову перевірку.",
        not_kept = "Браузер не зберіг результат перевірки, тому сайт запитав її знову. Дозвольте файли cookie для цього сайту та натисніть «Повторити».",
        cookies = "Для цієї перевірки потрібні файли cookie. Дозвольте їх для цього сайту та натисніть «Повторити».",
        script = "Потрібен JavaScript", script_text = "Сайт отримує дуже багато запитів, і йому потрібен JavaScript, щоб переконатися, що його відвідує людина. Увімкніть JavaScript і оновіть сторінку або зв'яжіться з власником сайту.",
    },
    ar = {
        [403] = {"تم رفض الوصول", "هذا الطلب غير مسموح به."}, [421] = {"موقع غير معروف", "هذا العنوان غير متاح هنا."},
        [429] = {"طلبات كثيرة جدًا", "تم إرسال عدد كبير جدًا من الطلبات. انتظر قليلًا ثم حاول مرة أخرى."},
        [500] = {"حدث خطأ ما", "تعذّر إكمال الطلب. حاول مرة أخرى بعد قليل."},
        [502] = {"الموقع غير متاح", "تعذّر الوصول إلى الموقع. حاول مرة أخرى بعد قليل."},
        [503] = {"غير متاح مؤقتًا", "لا يستطيع هذا الموقع الرد الآن. حاول مرة أخرى بعد قليل."},
        [504] = {"لم يستجب الموقع", "استغرق الموقع وقتًا طويلًا جدًا للرد. حاول مرة أخرى بعد قليل."},
        other = {"لم يكتمل الطلب", "تعذّر إكمال الطلب."},
        mistake = "إذا كنت تعتقد أن هذا خطأ، فأرسل الرقم المرجعي أدناه إلى مالك الموقع.", repeated = "إذا استمر حدوث ذلك، فأرسل الرقم المرجعي أدناه إلى مالك الموقع.",
        address = "عنوان IP الخاص بك", time = "الوقت", reference = "الرقم المرجعي",
        check = "فحص المتصفح", wait = "يرجى الانتظار", checking = "نفحص متصفحك الآن. يستغرق ذلك بضع ثوانٍ، ثم تتابع الصفحة تلقائيًا.",
        confirming = "جارٍ التأكيد مع الموقع.", done = "تم. جارٍ فتح الموقع.", progress = "تقدّم الفحص", failed = "لم يكتمل الفحص", retry = "حاول مرة أخرى",
        refused = "لم يقبل الموقع الفحص. اختر «حاول مرة أخرى» لبدء فحص جديد.",
        unreachable = "تعذّر وصول الفحص إلى الموقع. تحقق من اتصالك ثم اختر «حاول مرة أخرى».",
        slow = "يستغرق هذا وقتًا أطول من اللازم. اختر «حاول مرة أخرى» لبدء فحص جديد.",
        not_kept = "لم يحتفظ متصفحك بنتيجة الفحص، لذلك طلبها الموقع مرة أخرى. اسمح بملفات تعريف الارتباط لهذا الموقع ثم اختر «حاول مرة أخرى».",
        cookies = "يحتاج هذا الفحص إلى ملفات تعريف الارتباط. اسمح بها لهذا الموقع ثم اختر «حاول مرة أخرى».",
        script = "يلزم تشغيل JavaScript", script_text = "يتلقى هذا الموقع عددًا كبيرًا من الطلبات ويحتاج إلى JavaScript للتأكد من أن الزائر إنسان. فعّل JavaScript وأعد تحميل الصفحة، أو تواصل مع مالك الموقع.",
    },
    id = {
        [403] = {"Akses ditolak", "Permintaan ini tidak diizinkan."}, [421] = {"Situs tidak dikenal", "Alamat ini tidak dilayani di sini."},
        [429] = {"Terlalu banyak permintaan", "Terlalu banyak permintaan dikirim. Tunggu sebentar, lalu coba lagi."},
        [500] = {"Terjadi kesalahan", "Permintaan tidak dapat diselesaikan. Coba lagi sebentar lagi."},
        [502] = {"Situs tidak tersedia", "Situs tidak dapat dihubungi. Coba lagi sebentar lagi."},
        [503] = {"Tidak tersedia untuk sementara", "Situs ini belum bisa menjawab saat ini. Coba lagi sebentar lagi."},
        [504] = {"Situs tidak menjawab", "Situs terlalu lama menjawab. Coba lagi sebentar lagi."},
        other = {"Permintaan tidak selesai", "Permintaan tidak dapat diselesaikan."},
        mistake = "Jika menurut Anda ini keliru, kirim nomor referensi di bawah kepada pemilik situs.", repeated = "Jika terus terjadi, kirim nomor referensi di bawah kepada pemilik situs.",
        address = "Alamat IP Anda", time = "Waktu", reference = "Referensi",
        check = "Pemeriksaan browser", wait = "Mohon bersabar", checking = "Kami sedang memeriksa browser Anda. Ini perlu beberapa detik, lalu halaman berlanjut sendiri.",
        confirming = "Mengonfirmasi dengan situs.", done = "Selesai. Membuka situs.", progress = "Kemajuan pemeriksaan", failed = "Pemeriksaan tidak selesai", retry = "Coba lagi",
        refused = "Situs tidak menerima pemeriksaan ini. Pilih “Coba lagi” untuk memulai yang baru.",
        unreachable = "Pemeriksaan tidak dapat menghubungi situs. Periksa koneksi Anda, lalu pilih “Coba lagi”.",
        slow = "Ini lebih lama dari seharusnya. Pilih “Coba lagi” untuk memulai pemeriksaan baru.",
        not_kept = "Browser Anda tidak menyimpan hasil pemeriksaan, jadi situs memintanya lagi. Izinkan cookie untuk situs ini, lalu pilih “Coba lagi”.",
        cookies = "Pemeriksaan ini memerlukan cookie. Izinkan cookie untuk situs ini, lalu pilih “Coba lagi”.",
        script = "JavaScript diperlukan", script_text = "Situs ini sedang menerima sangat banyak permintaan dan memerlukan JavaScript untuk memastikan bahwa pengunjungnya manusia. Aktifkan JavaScript dan muat ulang halaman, atau hubungi pemilik situs.",
    },
    ja = {
        [403] = {"アクセスが拒否されました", "このリクエストは許可されていません。"}, [421] = {"不明なサイト", "このアドレスはここでは提供されていません。"},
        [429] = {"リクエストが多すぎます", "送信されたリクエストが多すぎます。しばらく待ってから、もう一度お試しください。"},
        [500] = {"問題が発生しました", "リクエストを完了できませんでした。しばらくしてからもう一度お試しください。"},
        [502] = {"サイトを利用できません", "サイトに接続できませんでした。しばらくしてからもう一度お試しください。"},
        [503] = {"一時的に利用できません", "このサイトは現在応答できません。しばらくしてからもう一度お試しください。"},
        [504] = {"サイトが応答しませんでした", "サイトの応答に時間がかかりすぎました。しばらくしてからもう一度お試しください。"},
        other = {"リクエストは完了しませんでした", "リクエストを完了できませんでした。"},
        mistake = "誤りと思われる場合は、下の参照番号をサイトの管理者にお送りください。", repeated = "繰り返し発生する場合は、下の参照番号をサイトの管理者にお送りください。",
        address = "お使いの IP アドレス", time = "時刻", reference = "参照番号",
        check = "ブラウザーの確認", wait = "しばらくお待ちください", checking = "ブラウザーを確認しています。数秒で終わり、ページは自動的に進みます。",
        confirming = "サイトに確認しています。", done = "完了しました。サイトを開いています。", progress = "確認の進行状況", failed = "確認が完了しませんでした", retry = "再試行",
        refused = "サイトが確認を受け付けませんでした。「再試行」を選んで、もう一度開始してください。",
        unreachable = "サイトに接続できませんでした。接続を確認してから「再試行」を選んでください。",
        slow = "通常より時間がかかっています。「再試行」を選んで、確認をやり直してください。",
        not_kept = "ブラウザーに確認結果が保存されなかったため、サイトが再度確認を求めました。このサイトの Cookie を許可してから「再試行」を選んでください。",
        cookies = "この確認には Cookie が必要です。このサイトの Cookie を許可してから「再試行」を選んでください。",
        script = "JavaScript が必要です", script_text = "このサイトには大量のリクエストが届いており、人がアクセスしていることを確認するために JavaScript が必要です。JavaScript を有効にして再読み込みするか、サイトの管理者にお問い合わせください。",
    },
    ko = {
        [403] = {"접근이 거부되었습니다", "이 요청은 허용되지 않습니다."}, [421] = {"알 수 없는 사이트", "이 주소는 여기에서 제공되지 않습니다."},
        [429] = {"요청이 너무 많습니다", "요청이 너무 많이 전송되었습니다. 잠시 기다렸다가 다시 시도하세요."},
        [500] = {"문제가 발생했습니다", "요청을 완료할 수 없습니다. 잠시 후 다시 시도하세요."},
        [502] = {"사이트를 사용할 수 없습니다", "사이트에 연결할 수 없습니다. 잠시 후 다시 시도하세요."},
        [503] = {"일시적으로 사용할 수 없습니다", "이 사이트는 지금 응답할 수 없습니다. 잠시 후 다시 시도하세요."},
        [504] = {"사이트가 응답하지 않았습니다", "사이트의 응답이 너무 오래 걸렸습니다. 잠시 후 다시 시도하세요."},
        other = {"요청이 완료되지 않았습니다", "요청을 완료할 수 없습니다."},
        mistake = "오류라고 생각되면 아래 참조 번호를 사이트 소유자에게 보내 주세요.", repeated = "문제가 계속되면 아래 참조 번호를 사이트 소유자에게 보내 주세요.",
        address = "내 IP 주소", time = "시간", reference = "참조 번호",
        check = "브라우저 확인", wait = "잠시만 기다려 주세요", checking = "브라우저를 확인하고 있습니다. 몇 초가 걸리며 페이지는 자동으로 계속됩니다.",
        confirming = "사이트에 확인하는 중입니다.", done = "완료되었습니다. 사이트를 여는 중입니다.", progress = "확인 진행률", failed = "확인이 완료되지 않았습니다", retry = "다시 시도",
        refused = "사이트가 확인을 받아들이지 않았습니다. '다시 시도'를 선택해 새로 시작하세요.",
        unreachable = "사이트에 연결할 수 없습니다. 연결을 확인한 다음 '다시 시도'를 선택하세요.",
        slow = "예상보다 오래 걸리고 있습니다. '다시 시도'를 선택해 새로 확인하세요.",
        not_kept = "브라우저가 확인 결과를 저장하지 않아 사이트가 다시 요청했습니다. 이 사이트의 쿠키를 허용한 다음 '다시 시도'를 선택하세요.",
        cookies = "이 확인에는 쿠키가 필요합니다. 이 사이트의 쿠키를 허용한 다음 '다시 시도'를 선택하세요.",
        script = "JavaScript가 필요합니다", script_text = "이 사이트에 매우 많은 요청이 들어오고 있어, 사람이 방문했는지 확인하려면 JavaScript가 필요합니다. JavaScript를 켜고 새로고침하거나 사이트 소유자에게 문의하세요.",
    },
    ["zh-Hans"] = {
        [403] = {"访问被拒绝", "此请求不被允许。"}, [421] = {"未知网站", "此处不提供该地址的服务。"},
        [429] = {"请求过多", "发送的请求过多。请稍等片刻后重试。"},
        [500] = {"出现问题", "无法完成请求。请稍后重试。"},
        [502] = {"网站不可用", "无法连接到该网站。请稍后重试。"},
        [503] = {"暂时不可用", "该网站目前无法响应。请稍后重试。"},
        [504] = {"网站没有响应", "网站响应时间过长。请稍后重试。"},
        other = {"请求未完成", "无法完成请求。"},
        mistake = "如果您认为这是误判，请将下方的参考编号发送给网站所有者。", repeated = "如果问题持续出现，请将下方的参考编号发送给网站所有者。",
        address = "您的 IP 地址", time = "时间", reference = "参考编号",
        check = "浏览器检查", wait = "请耐心等待", checking = "我们正在检查您的浏览器。这需要几秒钟，随后页面会自动继续。",
        confirming = "正在与网站确认。", done = "已完成。正在打开网站。", progress = "检查进度", failed = "检查未完成", retry = "重试",
        refused = "网站未接受此次检查。请选择“重试”重新开始。",
        unreachable = "检查无法连接到网站。请检查网络连接，然后选择“重试”。",
        slow = "所用时间超出预期。请选择“重试”重新检查。",
        not_kept = "您的浏览器没有保存检查结果，因此网站再次要求检查。请允许此网站使用 Cookie，然后选择“重试”。",
        cookies = "此检查需要 Cookie。请允许此网站使用 Cookie，然后选择“重试”。",
        script = "需要 JavaScript", script_text = "该网站正在处理大量请求，需要 JavaScript 来确认访问者是真人。请启用 JavaScript 并重新加载页面，或联系网站所有者。",
    },
    ["zh-Hant"] = {
        [403] = {"存取遭拒", "此要求不被允許。"}, [421] = {"未知的網站", "此處不提供該位址的服務。"},
        [429] = {"要求過多", "傳送的要求過多。請稍候片刻再試一次。"},
        [500] = {"發生問題", "無法完成要求。請稍後再試一次。"},
        [502] = {"網站無法使用", "無法連線至該網站。請稍後再試一次。"},
        [503] = {"暫時無法使用", "該網站目前無法回應。請稍後再試一次。"},
        [504] = {"網站沒有回應", "網站回應時間過長。請稍後再試一次。"},
        other = {"要求未完成", "無法完成要求。"},
        mistake = "如果您認為這是誤判，請將下方的參考編號傳送給網站擁有者。", repeated = "如果問題持續發生，請將下方的參考編號傳送給網站擁有者。",
        address = "您的 IP 位址", time = "時間", reference = "參考編號",
        check = "瀏覽器檢查", wait = "請耐心等候", checking = "我們正在檢查您的瀏覽器。這需要幾秒鐘，之後頁面會自動繼續。",
        confirming = "正在與網站確認。", done = "已完成。正在開啟網站。", progress = "檢查進度", failed = "檢查未完成", retry = "重試",
        refused = "網站未接受此次檢查。請選擇「重試」重新開始。",
        unreachable = "檢查無法連線至網站。請檢查網路連線，然後選擇「重試」。",
        slow = "所需時間超出預期。請選擇「重試」重新檢查。",
        not_kept = "您的瀏覽器沒有保留檢查結果，因此網站再次要求檢查。請允許此網站使用 Cookie，然後選擇「重試」。",
        cookies = "此檢查需要 Cookie。請允許此網站使用 Cookie，然後選擇「重試」。",
        script = "需要 JavaScript", script_text = "該網站正在處理大量要求，需要 JavaScript 來確認訪客是真人。請啟用 JavaScript 並重新載入頁面，或聯絡網站擁有者。",
    },
}

-- The other languages keep their words in a file of their own. What that file leaves out uses the nearest text of the same language.
local short = require "edge_pages_short"
for language, words in pairs(short.TEXTS) do
    local texts = {}
    for index, place in ipairs(short.ORDER) do
        if place[2] then
            texts[place[1]] = texts[place[1]] or {}
            texts[place[1]][place[2]] = words[index]
        else
            texts[place[1]] = words[index]
        end
    end
    texts[421], texts[500], texts[504] = texts.other, texts.other, texts[503]
    texts.repeated, texts.progress, texts.not_kept = texts.mistake, texts.check, texts.cookies
    texts.confirming, texts.done = texts.checking, texts.checking
    M.TEXTS[language] = texts
end

-- The languages of a country in the order they are tried. Every country of GeoVocabulary is listed, also the ones that read English;
-- an unknown country reads English. Where a country has several, the visitor's browser chooses among them, and the first one is used
-- when it names none of them.
M.COUNTRIES = {}
for languages, countries in pairs({
    ["en"] = "US GB IE AU NZ AS AG AI AQ BB BM BS BT BW BZ CC CK CX DM ER FJ FK FM GD GG GH GI GM GS GU GY HM IM IO JE JM KI KN KY LC LR MH MP MS LS MU MV MW NA NF NG NR NU PG PN PW SB SH SL SS SZ TC TK TO TT TV UM VC VG VI VU WS ZA ZM ZW",
    ["en fr"] = "CA", ["en zh-Hans ms"] = "SG", ["en sw"] = "UG", ["en fr sw"] = "RW", ["en nl"] = "SX",
    ["de"] = "DE AT LI", ["de fr it"] = "CH", ["fr de"] = "LU", ["nl fr de"] = "BE", ["nl"] = "NL SR AW CW BQ",
    ["fr"] = "FR MC SN CI ML BF NE TG BJ GA CG CD GN MG HT RE GP MQ GF NC PF BL MF PM TF WF YT CF BI", ["fr en"] = "CM SC", ["fr ar"] = "KM DJ TD",
    ["es"] = "ES MX AR CO PE VE CL EC GT CU BO DO HN PY SV NI CR PA UY GQ AD", ["es en"] = "PR",
    ["pt"] = "PT BR AO MZ GW CV ST TL", ["it"] = "IT SM VA", ["en it"] = "MT",
    ["pl"] = "PL", ["tr"] = "TR", ["uk ru"] = "UA", ["ru"] = "RU BY", ["ru uz"] = "KG TJ TM", ["kk ru"] = "KZ", ["uz ru"] = "UZ",
    ["ar"] = "SA AE EG IQ JO KW LY OM QA SY YE BH SD PS EH SO", ["ar fr"] = "MA DZ TN MR LB", ["he ar ru"] = "IL", ["fa"] = "IR", ["fa uz"] = "AF",
    ["ur en"] = "PK", ["hi en bn ur ne"] = "IN", ["bn"] = "BD", ["ne"] = "NP", ["si en"] = "LK",
    ["id"] = "ID", ["ms en zh-Hans"] = "MY", ["ms en"] = "BN", ["fil en"] = "PH", ["th"] = "TH", ["vi"] = "VN", ["km"] = "KH", ["lo"] = "LA", ["my"] = "MM",
    ["ja"] = "JP", ["ko"] = "KR KP", ["zh-Hans"] = "CN", ["zh-Hant"] = "TW", ["zh-Hant en"] = "HK", ["zh-Hant pt"] = "MO", ["mn"] = "MN",
    ["sv"] = "SE AX", ["fi sv"] = "FI", ["nb"] = "NO SJ BV", ["da"] = "DK GL FO", ["is"] = "IS", ["et ru"] = "EE", ["lv ru"] = "LV", ["lt"] = "LT",
    ["cs"] = "CZ", ["sk"] = "SK", ["hu"] = "HU", ["ro"] = "RO", ["ro ru"] = "MD", ["bg"] = "BG", ["el"] = "GR", ["el tr en"] = "CY",
    ["sr"] = "RS ME", ["hr"] = "HR", ["bs hr sr"] = "BA", ["sl"] = "SI", ["mk sq"] = "MK", ["sq"] = "AL", ["sq sr"] = "XK",
    ["ka"] = "GE", ["hy"] = "AM", ["az"] = "AZ", ["sw en"] = "TZ KE", ["am"] = "ET",
}) do
    local list = {}
    for language in languages:gmatch("%S+") do list[#list + 1] = language end
    for country in countries:gmatch("%S+") do M.COUNTRIES[country] = list end
end

-- The language of a tag from Accept-Language, as named above. Chinese is told apart by script or region.
local function known(tag)
    tag = tag:lower()
    local primary = tag:match("^%a+")
    if primary == "zh" then return (tag:find("hant", 1, true) or tag:find("-tw", 1, true) or tag:find("-hk", 1, true) or tag:find("-mo", 1, true)) and "zh-Hant" or "zh-Hans" end
    return ({no = "nb", nn = "nb", tl = "fil", iw = "he"})[primary] or primary
end

function M.language(country, accept_language)
    local languages = M.COUNTRIES[country or ""]
    if not languages then return "en" end
    if #languages > 1 then
        local best, best_weight
        local entries = 0
        for entry in tostring(accept_language or ""):sub(1, 512):gmatch("[^,]+") do
            entries = entries + 1
            if entries > 20 then break end
            local tag = entry:match("^%s*([%a%d%-]+)")
            local weight = tonumber(entry:match(";%s*q=([%d%.]+)")) or 1
            local language = tag and known(tag)
            for _, candidate in ipairs(languages) do
                if candidate == language and weight > 0 and (not best or weight > best_weight) then best, best_weight = language, weight end
            end
        end
        if best then return best end
    end
    return languages[1]
end

local RIGHT_TO_LEFT = {ar = true, fa = true, he = true, ur = true}
function M.direction(language) return RIGHT_TO_LEFT[language] and "rtl" or "ltr" end

function M.texts(language) return M.TEXTS[language] or M.TEXTS.en end

return M
