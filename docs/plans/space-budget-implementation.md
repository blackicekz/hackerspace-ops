# План реализации учёта взносов и донатов

Источники требований — [пользовательские сценарии](../../specs/features/space-budget/SCENARIOS.md), [агентские сценарии](../../specs/features/space-budget/AGENT-SCENARIOS.md), [модель данных](../../specs/features/space-budget/DATA-MODEL.md) и [жизненный цикл](../../specs/features/space-budget/PAYMENT-LIFECYCLE.md). Первая очередь включает B01–B05 и B12–B17. B11 описан как предложение. Расходы помимо возврата, спонсорство, расчёты D&D и публикация анонсов остаются в следующих очередях.

## Граница между агентом и backend

Текущий Telegram entry point находится в `projects/agent/src/hackerspace_agent/infrastructure/bootstrap.py`. Backend уже выделен в собственный проект с прикладными сценариями и адаптерами. Путь учёта бюджета добавляем рядом с существующим каркасом.

| Компонент | Ответственность |
|---|---|
| Telegram-адаптер | Принимает личные сообщения и квитанции, читает ID отправителя из Telegram update и передаёт их в backend. Доставляет ответы участникам и сообщения администратору по заданному маршруту. |
| Агент | Понимает фразу, выбирает разрешённое действие, формулирует ответ и задаёт конкретный вопрос, когда данных мало. На каждый ход получает из backend текущий случай, допустимые действия и недостающие сведения. |
| Backend | Хранит случаи, основания платежа и решения, определяет полномочия, сравнивает реквизиты, рассчитывает суммы, проверяет разнесение, меняет статус, ведёт фактическую кассу и строит проекцию журнала. |
| Google Sheets | Показывает привычные строки и отчёты. Backend публикует проекцию с устойчивой привязкой строки к операции. |

Агент получает разрешённые действия и контекст через внутренний версионированный API. В агенте достаточно временного контекста одного хода. Для ответа на уточнение после перезапуска backend возвращает открытый случай по входящим Telegram-идентификаторам. Когда подходят несколько случаев, агент уточняет, к какому относится ответ. Экран профиля, настройки личности и долговременная память агента для этого процесса не нужны.

Предлагаемый набор операций API: открыть ход с сообщением и сведениями из квитанции, прочитать открытый случай и историю взносов по месяцам, подать или уточнить утверждение, согласовать разнесение, применить решение Николая, учесть выплаченный возврат и связать его с авансами, передать запрос администратору. Входы и выходы типизированы. Backend проверяет команду при каждом вызове и возвращает результат либо недостающие поля. Согласование разнесения и решение о зачислении — отдельные операции. Сервисный интерфейс принимает доказуемо полученные транспортом ID, а поля, извлечённые моделью, используются как предложения.

## Роли и уведомления

- В конфигурации задаются Telegram ID Николая, администратора бота и господина Собаки, а также ID резидентского чата. Николай принимает решения о получении денег и ведёт возвраты. Администратор получает обращения, с которыми агент не может помочь. Господин Собака получает роль ответственного за события, команды по событиям в этой очереди отсутствуют. Если один ID задан в нескольких ролях, действуют полномочия каждой роли.
- Резидентство определяется по членству в настроенном чате. Гость может сообщить о донате. Для определения статуса другого пользователя Telegram документирует гарантированную работу `getChatMember`, когда бот является администратором чата. Перед подключением к живому чату проверить эту предпосылку. Ошибку чтения членства показываем как неопределённость и сохраняем возможность обычного уточнения. [Telegram Bot API](https://core.telegram.org/bots/api#getchatmember)
- Запрос вне поддерживаемых возможностей получает понятный ответ и направляется администратору с кратким описанием и ссылкой на случай, когда она доступна. Уточнение целевого месяца, назначения или имени и ожидание подтверждения Николая идут по обычному сценарию. Если запрос поддерживается, но операция не выполнена, ответ отражает реальный результат. Проверки используют фальшивого получателя уведомлений.

## Порядок реализации

### 1. Ядро и контракты

1. Добавить хранилище участников, назначений и тарифов по периоду, способов и получателей платежа, платёжных случаев, оснований, решений Николая, разнесений и возвратов. Связать Telegram ID и журнальное имя. Хранить отдельно отправителя сообщения, фактического отправителя денег, получателя и резидента, в пользу которого внесён взнос. Для тарифа сохранять ориентир и согласованную фактическую сумму.
2. Реализовать переходы из «Утверждения» в «Подтверждение» и «Не получен». «Утверждение» отображается как «План», подтверждённый платёж как «Факт». «Не получен» сохраняется в истории, исключён из плана и факта. При ручном вводе Николай может сразу подтвердить известное поступление. После подтверждения фактическая касса увеличивается один раз даже при неполном разнесении. Полный набор строк должен равняться заявленной сумме для плана и полученной сумме для факта. Повторы одного платежа и отдельные одинаковые по виду переводы покрыть разными примерами.
3. Обработать точное совпадение ожидаемого номера получателя, точное несовпадение и невозможность сравнения. Для посредника хранить основания обоих этапов и связывать их с одним итоговым перечислением. При взносе за другого человека сохранить плательщика и отнести взнос к указанному резиденту. При точном несовпадении не создавать запись по этой квитанции и попросить правильную. При невозможности сравнения оставить случай на уточнении или передать Николаю для ручного ввода. Для посредника приход создаётся только после подтверждения поступления в спейс.
4. Реализовать возврат полученной предоплаты. Фактическая выплата уменьшает кассу один раз. Когда Николай установит исходные строки, сторно распределяется по ним и наследует резидента и целевой месяц; один возврат может покрывать несколько авансов. Сумма всех распределений равна фактической выплате, а совокупное сторно каждой исходной строки ограничено её неиспользованной суммой.
5. Использовать транзакционное хранилище, начиная с SQLite на постоянном томе одного экземпляра backend. Запись состояния, финансового эффекта и задания на обновление журнала в одной транзакции позволяет повторять доставку без повторного изменения кассы. Для внешней строки нужен устойчивый идентификатор вне девяти отображаемых полей, например на служебном листе, и проверка соответствия при повторе. Способ привязки проверить на отдельной тестовой таблице перед включением назначения рабочей.

### 2. Telegram и агент

1. Подключить PDF и изображения к адаптеру извлечения реквизитов. Сохранить точный результат извлечения, включая отсутствие читаемого поля. Текст сообщения, Telegram-отправитель и сведения чека передавать раздельно.
2. Реализовать цикл «прочитать случай → предложить действие → получить типизированный результат backend → ответить». Ключи сценария, выбранные идентификаторы и предыдущие уточнения хранит backend. Дать отдельно проверить маршрут Николая, резидента, гостя и администратора.
3. Покрыть разговоры с несколькими уточнениями. В случае 60 000 ₸ агент формулирует вопрос о взносе «Резидент+» 40 000 ₸ и оставшихся 20 000 ₸. Если резидент подтверждает донат, комплект содержит ровно два назначения; целевые периоды уточняются по A02. Отсутствие записи за прошлый месяц помогает задать вопрос, но не создаёт долг и не меняет целевой период по умолчанию.

### 3. Журнал и проверка срезом

Спроецировать девять полей «Движения ДС» по таблице соответствия из модели. `СуммаИтог` вычисляется из типа и знака суммы. Целевой месяц хранится как календарный месяц с годом, а исторический код находится в справочнике периодов. `План/Факт` выводится из состояния получения, а техническое сторно поступления сохраняет исходные целевые месяцы. Общая фактическая касса рассчитывается из денежных событий. Фактическая сводная по месяцам рассчитывается из действующего разнесения. Если фактическая касса изменилась, а месяцы ещё неизвестны, показать сумму как неразнесённую. Итоговая строка баланса рассчитывается отдельно.

Исторические строки пока служат референсом. На обезличенных примерах проверить одинаковые строки разных операций, перенос через ноябрьскую границу годов, отрицательные строки возврата, отличия даты от целевого месяца и пустые исторические комментарии. Источник истории, начальный остаток, правила записи в рабочий лист и импорт сверить перед переключением.

## Проверка и состав PR

| Уровень | Что запускать и какую проверку приложить |
|---|---|
| Backend | Детерминированные проверки переходов, идентификации и разнесения, возвратов, снимков кассы/плана/факта, повторов и проекции. Снять значения до и после пограничных сценариев. |
| Граница API и транспорт | Интеграционные прогоны с временной БД, синтетическими Telegram update, фальшивыми членством, извлечением, таблицей и получателем уведомлений. Проверить возобновление разговора после перезапуска и ошибку записи проекции. |
| Диалоги | Версионированные шаги и семантические ожидания по образцу `chipmoney2/design/product/transcripts/mvp-1/README.md`. Ожидаемые изменения backend хранить в проверочных данных оценщика. Replay тестирует маршруты и изменение состояния. Отдельный прогон с живой моделью оценивает смысл уточнений и ответов по тем же сценариям, когда профиль модели доступен. |
| Проект | Выполнить `docker compose run --rm app check` и приложить результат, результаты целевых тестов и идентификаторы сценариев к PR. Реальные Telegram update, квитанции и рабочая таблица в тестах не используются. |

Начальный пример B12 есть в [синтетическом сценарии](../../tests/fixtures/space-budget/mixed-contribution.json). Шаги проверки и состав PR описаны в [SDLC проекта](../development/sdlc.md).

При проверке PR связать каждый сценарий первой очереди с тестом или явно отметить отсутствие проверки. Для живого прогона указать профиль модели, версию сценариев и результаты по каждому разговору. До согласования частичные поступления, наличные, зачёты покупок, исправление после возврата, пересмотр решения о получении и неизвестное правило целевого месяца доната передаются на ручное решение по действующим сценариям.

## Решения по итогам Swarm Mode

- **Учёт.** Отклонён расчёт фактической кассы по строкам Google Sheets. Касса должна меняться при подтверждении получения и при выплате возврата, в том числе до распределения по периодам.
- **Полномочия и диалог.** Выбраны явные backend-команды с контекстом текущего случая. Из Chipmoney2 переносится способ проверять семантику разговора и наблюдаемое состояние, а интерфейсы профиля и памяти для взносов не требуются.
- **Проверяемость.** Диалоги, проверка полномочий, формулы и доставка уведомлений имеют разные точки наблюдения. Локальный replay показывает воспроизводимость сценария; вывод о поведении модели требует отдельного живого прогона.

## Execution checkpoint

Owner for the current slice is Codex. The first connected flow is B12/A09. A local
SQLite proof of concept used the synthetic fixture's 60,000 KZT receipt and separate
cash and monthly views. Claim contributed zero, confirmation without allocation
contributed 60,000 KZT to cash and zero monthly rows, and the complete draft yielded
two monthly rows without changing cash. The proof covers the accounting separation
only. There was no production API, persistence across restart, receipt extraction or
model call in that experiment.

Next stable step is to spell out the API contracts and run a targeted Red Team review
of B12/A09 before implementing its production composition. Then cover the remaining
first-queue paths in dependency order. Production replay, live interpretation and
integration verification are NOT RUN. No matching budget Issue was present in the
open Issue list at inspection; do not link the calendar or inventory Issues.

The initial [API boundary](../../specs/features/space-budget/BACKEND-API.md) now defines
the actor, case and typed outcomes for the first slice. [Minimal behavior
screens](../../specs/features/space-budget/AGENT-SCREENS.md) describe the reads by
the agent. The next gate is targeted Red Team review of this boundary and the plan.

The first Red Team findings identified an underspecified replay gate and accountant
case selection. The fixture now waits for the recorded provisional split, with the
donation period still unset, then supplies the accountant's reply tied to the same
case. The synthetic receipt includes its date and recipient. Keep the accountant's
allocation agreement and receipt decision as separate typed actions.

The Red Team authority check also clarified that the accountant owns allocation
agreement and donation period assignment. The API contract names one owner for
terminal inability notifications and specifies the resident confirmation refusal
test. These changes address the review findings at the contract level. The test
and production implementation remain to be run.

## Current verification

The implementation is on [draft PR #9](https://github.com/blackicekz/hackerspace-ops/pull/9).
The earlier execution checkpoint records the design phase. B12/A09 now runs
through the Telegram handler, agent loop, budget API and a temporary SQLite
database using scripted model responses. The live provider evaluation reads the
same versioned fixture and checks both the first clarification and the final
financial state. That evaluation uses a host with Codex CLI signed in to ChatGPT. The live run is deferred.
The Sheets synchronization currently has offline request and retry tests. A
dedicated external test tab has yet to be verified.

| First-queue scenario | Current verification |
|---|---|
| B01 | API acceptance tests cover accountant entry and confirmation of an existing claim. |
| B02 | API acceptance test covers one confirmed receipt and three contribution months. Model dialogue remains unverified. |
| B03 | API acceptance tests cover a named guest donation and its purpose. Telegram replay covers the mixed payment. |
| B04 | API tests cover receipt identity and same-amount distinct transfers. Forwarding without a bank reference still needs an operator decision. |
| B05 | API and SQLite test covers actual payout, repeated allocation and the cumulative limit. |
| B12 | Deterministic Telegram replay covers the initial question, split and confirmation. Live model evaluation is still open. |
| B13 | API test covers actual contributions by month. Live question phrasing is still open. |
| B14 | API tests cover mismatched and unreadable destination. |
| B15–B16 | SQLite tests cover intermediary receipts, third-party attribution and resubmission. The live dialogues are still open. |
| B17 | Telegram replay downloads a synthetic PDF, claims the receipt and records the accountant's nonreceipt decision. It checks evidence retention and zero contribution to plan, cash and factual rows. |
