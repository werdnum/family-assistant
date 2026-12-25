// Hand-written examples of tool calls and responses. Everything here is invented: never paste
// recorded calls into this file. findNonSyntheticValues() in ./syntheticFixtureCheck.js describes
// the conventions the values follow, and its test enforces them.

const uuid = (n) => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`;
const calendarUrl = (name) => `https://calendar.example.com/dav/calendars/example-user/${name}/`;

let sequence = 0;

const nextTimestamp = () => {
  sequence += 1;
  const minutes = String(Math.floor(sequence / 60)).padStart(2, '0');
  const seconds = String(sequence % 60).padStart(2, '0');
  return `2030-01-01T09:${minutes}:${seconds}.000001+00:00`;
};

const testCase = (name, args, content) => {
  const timestamp = nextTimestamp();
  const id = `call_example_${String(sequence).padStart(28, '0')}`;
  return {
    tool_call: { id, type: 'function', function: { name, arguments: JSON.stringify(args) } },
    tool_response: {
      tool_call_id: id,
      content: typeof content === 'string' ? content : JSON.stringify(content, null, 2),
      timestamp: nextTimestamp(),
      error_traceback: null,
    },
    timestamp,
  };
};

const casesFor = (name, cases) => cases.map(([args, content]) => testCase(name, args, content));

const repeat = (count, render) => Array.from({ length: count }, (_, index) => render(index + 1));

const calendarEvents = (count, label) =>
  [
    `Found ${count} event(s):`,
    ...repeat(count, (n) => {
      const day = String(((n - 1) % 28) + 1).padStart(2, '0');
      return [
        `\n${n}. ${label} ${n}`,
        `   Start: 2030-02-${day} 10:00 UTC`,
        `   End: 2030-02-${day} 11:00 UTC`,
        `   UID: ${uuid(n)}`,
        `   Calendar: ${calendarUrl('example-shared')}`,
      ].join('\n');
    }),
  ].join('\n');

const webResults = (topic) =>
  repeat(10, (n) =>
    [
      `Title: Example result ${n} – ${topic}`,
      `Description: An <strong>invented</strong> summary of ${topic} &amp; related ideas… It covers the basics, common mistakes and what to try next.`,
      `URL: https://www.example.com/articles/${n}?topic=sample&page=${n}`,
    ].join('\n')
  ).join('\n\n');

const documentText = (sections) =>
  repeat(sections, (n) =>
    [
      `## Section ${n}: Sample “heading”`,
      '',
      'This paragraph is filler text for a made-up newsletter — it says "nothing" at length.',
      `<p>Read more at <a href="https://docs.example.org/sample/${n}">the sample page</a>.</p>`,
      '',
    ].join('\n')
  ).join('\n');

const documentMatches = (count) =>
  [
    'Found relevant documents:',
    ...repeat(count, (n) =>
      [
        `${n}. Title: Example document ${n} (Source: email)`,
        `   Document ID: ${n}`,
        `   Snippet: Dear Example Reader,\n\nThis is the "sample" body of message ${n}.`,
        `   <div>Contact: reader${n}@example.com</div>`,
        `   Link: https://mail.example.com/messages/${n}?ref=sample&view=full`,
        `   ${'Filler sentence for a long search snippet – nothing here is real. '.repeat(8)}`,
      ].join('\n')
    ),
  ].join('\n');

const deviceResult = (name, id) => ({
  speech: {},
  response_type: 'action_done',
  data: { targets: [], success: [{ name, type: 'entity', id }], failed: [] },
});

const liveContext = (temperature) => ({
  success: true,
  result: [
    'Live Context: An overview of the areas and the devices in this smart home:',
    ...repeat(60, (n) =>
      [
        `- names: Example Sensor ${n}`,
        '  domain: sensor',
        `  state: '${temperature + (n % 5)}'`,
        `  areas: Example Room ${(n % 6) + 1}`,
        '  attributes:',
        '    unit_of_measurement: °C',
        '    device_class: temperature',
      ].join('\n')
    ),
  ].join('\n'),
});

const place = (n) => ({
  name: `Example Cafe & Bar ${n}`,
  formatted_address: `${n} Example Street, Exampleville`,
  location: { lat: 0, lng: 0 },
});

const placeDetails = (n) => ({
  ...place(n),
  formatted_phone_number: '555-0100',
  website: `https://cafe-${n}.example.com/`,
  rating: 4.5,
  reviews: repeat(5, (r) => ({
    author_name: `Example Reviewer ${r}`,
    author_url: `https://maps.example.com/reviewers/${r}`,
    language: 'en',
    original_language: 'en',
    profile_photo_url: `https://images.example.com/reviewers/${r}/photo.png`,
    rating: ((r - 1) % 5) + 1,
    relative_time_description: `${r} weeks ago`,
    text: `Invented review ${r}.\n\n${'The sample menu was pleasant and the service was quick. '.repeat(6)}`,
    time: r,
    translated: false,
  })),
  opening_hours: {
    open_now: true,
    periods: [{ open: { day: 0, time: '0900' } }],
    weekday_text: [
      'Monday',
      'Tuesday',
      'Wednesday',
      'Thursday',
      'Friday',
      'Saturday',
      'Sunday',
    ].map((day) => `${day}: 9:00 am – 5:00 pm`),
  },
});

const placeMatch = (n, types) => ({
  ...place(n),
  place_id: `example-place-${n}`,
  rating: 4.5,
  types,
});

const listener = (id, overrides = {}) => ({
  id,
  name: `Example listener ${id}`,
  source: 'home_assistant',
  enabled: true,
  one_time: false,
  daily_executions: 0,
  last_execution_at: null,
  created_at: '2030-01-01T08:00:00.000001+00:00',
  ...overrides,
});

const reminderTaskId = `llm_callback_${uuid(1)}`;
const callbackTaskIds = [
  `example_callback_${uuid(2)}`,
  `example_callback_with_a_much_longer_prefix_${uuid(3)}`,
  `example_callback_recurring_2030-03-01T09:00:00+00:00_${uuid(4)}`,
];

const sampleScript = (steps) =>
  [
    '# Summarise sample events',
    'results = []',
    ...repeat(steps, (n) =>
      [
        `events_${n} = search_calendar_events(search_text="sample topic ${n}")`,
        `if "No events found" not in events_${n}:`,
        `    results.append({"step": ${n}, "text": events_${n}})`,
        '',
      ].join('\n')
    ),
    'print(json_encode(results))',
  ].join('\n');

const ingestSuccess = (id) =>
  `URL submitted for ingestion. Document ID: ${id}. Content will be queued for background processing.`;

export const toolTestCases = {
  search_calendar_events: casesFor('search_calendar_events', [
    [{ start_date: '2030-02-01' }, calendarEvents(85, 'Example event – café visit')],
    [{ start_date: '2030-02-02' }, calendarEvents(85, 'Example event – museum visit')],
    [{ search_text: 'sample recital' }, 'No events found matching the search criteria.'],
    [{ search_text: 'sample appointment' }, 'No events found matching the search criteria.'],
    [{ search_text: 'sample picnic' }, calendarEvents(1, 'Example picnic')],
    [{ search_text: 'sample trip' }, 'No events found matching the search criteria.'],
    [{ search_text: 'sample class' }, calendarEvents(13, 'Example class')],
  ]),
  create_event_listener: casesFor('create_event_listener', [
    [
      {
        name: 'Example arrival listener',
        source: 'home_assistant',
        condition_script:
          'return event.get("entity_id") == "person.example" and event.get("new_state") == "home"',
        listener_config: { action_config: { context: 'Say that the example person is home.' } },
        one_time: true,
      },
      { success: true, listener_id: 1, message: "Created listener 'Example arrival listener'" },
    ],
    [
      {
        name: 'Example document listener',
        source: 'indexing',
        action_type: 'wake_llm',
        listener_config: {
          match_conditions: { event_type: 'document_ready', document_type: 'example_newsletter' },
          action_config: { context: 'Read the sample newsletter and summarise any dates in it.' },
        },
      },
      { success: true, listener_id: 2, message: "Created listener 'Example document listener'" },
    ],
    [
      {
        name: 'Example door listener',
        source: 'home_assistant',
        listener_config: {
          match_conditions: { entity_id: 'binary_sensor.example_door', 'new_state.state': 'on' },
          action_config: { context: 'Mention that the example door opened.' },
        },
        one_time: true,
      },
      { success: true, listener_id: 3, message: "Created listener 'Example door listener'" },
    ],
  ]),
  brave_web_search: casesFor('brave_web_search', [
    [{ query: 'how to grow sample tomatoes' }, webResults('growing tomatoes')],
    [{ query: 'sample paper aeroplane folding guide' }, webResults('paper aeroplanes')],
    [{ query: 'example bread recipe' }, webResults('baking bread')],
  ]),
  get_full_document_content: casesFor('get_full_document_content', [
    [{ document_id: 1 }, documentText(34)],
    [{ document_id: 2 }, documentText(30)],
    [{ document_id: 3 }, documentText(3)],
  ]),
  query_recent_events: casesFor('query_recent_events', [
    [
      { source_id: 'indexing' },
      {
        events: [
          {
            event_id: 'example-event-1',
            source_id: 'indexing',
            timestamp: '2030-01-01T08:30:00.000001+00:00',
            event_data: {
              metadata: {
                source_id: 'example-newsletter-1',
                embedding_types: 3,
                total_embeddings: 12,
              },
              event_type: 'document_ready',
              document_id: 1,
              document_type: 'example_newsletter',
              document_title: 'Example Newsletter – Issue 1',
              document_metadata: {
                term: 1,
                week: 1,
                year: 2030,
                original_url: 'https://newsletter.example.org/issues/1',
              },
            },
            triggered_listeners: [],
          },
        ],
        count: 1,
        hours_queried: 24,
        source_filter: 'indexing',
      },
    ],
  ]),
  ingest_document_from_url: casesFor('ingest_document_from_url', [
    [
      {
        title: 'Example Newsletter – Issue 1',
        url_to_ingest: 'https://newsletter.example.org/issues/1',
        source_type: 'example_newsletter',
        source_id: 'example-newsletter-1',
        metadata_json: JSON.stringify({ term: 1, week: 1, year: 2030 }),
      },
      ingestSuccess(1),
    ],
    [
      {
        url_to_ingest: `https://files.example.com/downloads/${'nested-folder/'.repeat(9)}sample.pdf?version=1&download=true`,
        source_type: 'manual_url',
        source_id: uuid(5),
      },
      ingestSuccess(2),
    ],
    [
      {
        url_to_ingest: 'https://www.example.org/guides/sample-guide.html',
        source_type: 'example_web_page',
        source_id: 'https://www.example.org/guides/sample-guide.html',
      },
      ingestSuccess(3),
    ],
    [
      {
        title: 'Example Reference Guide',
        url_to_ingest: 'https://www.example.org/guides/reference.html',
        source_type: 'example_reference_document',
        source_id: 'example-reference-guide-2030',
      },
      ingestSuccess(4),
    ],
  ]),
  search_documents: casesFor('search_documents', [
    [{ query: 'sample invoice', source_types: ['email'] }, documentMatches(25)],
    [{ query: 'sample booking', source_types: ['email'] }, documentMatches(28)],
    [{ query: 'example newsletter' }, documentMatches(26)],
  ]),
  add_calendar_event: casesFor(
    'add_calendar_event',
    ['Example holiday', 'Example picnic', 'Example fair'].map((summary, index) => [
      {
        summary,
        start_time: `2030-04-0${index + 1}`,
        end_time: `2030-04-0${index + 2}`,
        all_day: true,
      },
      `OK. Event '${summary}' added to the calendar.`,
    ])
  ),
  maps_distance_matrix: casesFor('maps_distance_matrix', [
    [
      {
        origins: ['1 Example Street, Exampleville'],
        destinations: ['2 Example Avenue, Exampleville'],
        mode: 'driving',
      },
      {
        origin_addresses: ['1 Example Street, Exampleville'],
        destination_addresses: ['2 Example Avenue, Exampleville'],
        results: [
          {
            elements: [
              {
                status: 'OK',
                duration: { text: '10 mins', value: 600 },
                distance: { text: '5.0 km', value: 5000 },
              },
            ],
          },
        ],
      },
    ],
  ]),
  delegate_to_service: casesFor('delegate_to_service', [
    [
      {
        target_service_id: 'browser_profile',
        user_request: 'Open https://www.example.com/opening-hours and report the opening hours.',
      },
      'The sample page lists opening hours of 9 am to 5 pm every day.',
    ],
    [
      {
        target_service_id: 'browser_profile',
        user_request: 'Find the "sample" notice on the example site and summarise it.',
      },
      'I could not find the sample notice. The example site shows only a placeholder page with a short heading and one paragraph.',
    ],
    [
      {
        target_service_id: 'browser_profile',
        user_request:
          'Compare the three sample products on the example shop. For each one, list the price, the size and the main features, then recommend one of them for occasional use. '.repeat(
            3
          ),
      },
      `Here is the comparison you asked for:\n\n${documentText(16)}`,
    ],
  ]),
  browser_install: casesFor(
    'browser_install',
    repeat(3, () => [{}, 'MCP tool "browser_install" is not available: no browser was found.'])
  ),
  browser_navigate: casesFor('browser_navigate', [
    [
      { url: 'https://www.example.com/' },
      "Error executing tool 'browser_navigate': the browser is not installed.",
    ],
    [
      { url: 'https://www.example.com/search?q=sample+query&page=2' },
      "Error executing tool 'browser_navigate': navigation to the sample search page timed out.",
    ],
    [
      { url: 'https://www.example.org/' },
      "Error executing tool 'browser_navigate': the browser is not installed.",
    ],
  ]),
  list_pending_callbacks: casesFor('list_pending_callbacks', [
    [
      {},
      [
        'Pending LLM callbacks:',
        `- Task ID: ${reminderTaskId}`,
        '  Scheduled At: 2030-03-01 09:00:00 UTC',
        '  Context: Check the sample task list.',
      ].join('\n'),
    ],
    [{ limit: 5 }, 'No pending LLM callbacks found for this conversation.'],
    [
      { limit: 10 },
      [
        'Pending LLM callbacks:',
        ...callbackTaskIds
          .slice(0, 2)
          .flatMap((taskId, index) => [
            `- Task ID: ${taskId}`,
            `  Scheduled At: 2030-03-0${index + 1} 09:00:00 UTC`,
            '  Context: Remind the example person about the sample appointment and what to bring...',
          ]),
      ].join('\n'),
    ],
  ]),
  schedule_reminder: casesFor('schedule_reminder', [
    [
      { reminder_time: '2030-03-01T09:00:00+00:00', message: 'Water the sample plant' },
      'OK. Reminder scheduled for 2030-03-01T09:00:00+00:00.',
    ],
    [
      {
        reminder_time: '2030-03-02T09:00:00+00:00',
        message:
          'Pack the sample bag: a hat, a drink bottle, a snack and the example permission form. Leave ten minutes early because the example car park fills up quickly.',
      },
      'OK. Reminder scheduled for 2030-03-02T09:00:00+00:00.',
    ],
    [
      {
        reminder_time: '2030-03-03T09:00:00+00:00',
        message: 'Return the sample library books',
        follow_up: true,
        follow_up_interval: '1 hour',
        max_follow_ups: 2,
      },
      'OK. Reminder scheduled for 2030-03-03T09:00:00+00:00 (with follow-ups every 1 hour, up to 2 times).',
    ],
  ]),
  modify_calendar_event: casesFor('modify_calendar_event', [
    [
      {
        uid: uuid(6),
        calendar_url: calendarUrl('example-shared'),
        new_summary: 'Example dinner',
        new_start_time: '2030-04-01T18:00:00+00:00',
        new_end_time: '2030-04-01T20:00:00+00:00',
      },
      'Error: Failed to modify event. The sample event was not found.',
    ],
  ]),
  list_event_listeners: casesFor('list_event_listeners', [
    [{}, { success: true, listeners: [listener(1), listener(2, { one_time: true })], count: 2 }],
    [
      { source: 'home_assistant' },
      {
        success: true,
        listeners: [
          listener(3, {
            daily_executions: 1,
            last_execution_at: '2030-01-01T08:45:00.000001+00:00',
          }),
        ],
        count: 1,
      },
    ],
    [
      { source: 'home_assistant' },
      { success: true, listeners: [listener(3, { enabled: false })], count: 1 },
    ],
  ]),
  maps_place_details: casesFor('maps_place_details', [
    [{ place_id: 'example-place-1' }, placeDetails(1)],
    [{ place_id: 'example-place-2' }, placeDetails(2)],
  ]),
  maps_search_places: casesFor('maps_search_places', [
    [
      { query: 'Example Cafe & Bar 1', location: { latitude: 0, longitude: 0 } },
      { places: [placeMatch(1, ['cafe', 'food', 'establishment'])] },
    ],
    [
      { query: 'Example Cafe & Bar 2', location: { latitude: 0, longitude: 0 } },
      { places: [placeMatch(2, ['cafe', 'food', 'establishment'])] },
    ],
    [
      { query: 'example cafes', radius: 5000 },
      {
        places: [
          placeMatch(3, ['point_of_interest', 'establishment']),
          placeMatch(4, ['point_of_interest', 'establishment']),
        ],
      },
    ],
  ]),
  brave_local_search: casesFor('brave_local_search', [
    [{ query: 'example bakery in Exampleville' }, 'Error: Rate limit exceeded for local search'],
    [
      { query: 'example garden centre in Exampleville' },
      repeat(5, (n) =>
        [
          `Title: Example Garden Centre ${n}`,
          'Description: An <strong>invented</strong> garden centre &amp; nursery.',
          `URL: https://garden-${n}.example.com/`,
        ].join('\n')
      ).join('\n\n'),
    ],
  ]),
  schedule_future_callback: casesFor('schedule_future_callback', [
    [
      {
        callback_time: '2030-03-01T09:00:00+00:00',
        context:
          'Check whether https://www.example.com/tickets has released the sample tickets. If so, send the link.',
      },
      'OK. Callback scheduled for 2030-03-01T09:00:00+00:00.',
    ],
    [
      {
        callback_time: '2030-03-02T09:00:00+00:00',
        context: 'Look over the sample to-do list and suggest one item to finish today. '.repeat(7),
      },
      'OK. Callback scheduled for 2030-03-02T09:00:00+00:00.',
    ],
    [
      {
        callback_time: '2030-03-03T09:00:00+00:00',
        context: 'Ask how the example event went and offer to write a short sample note. '.repeat(
          6
        ),
      },
      'OK. Callback scheduled for 2030-03-03T09:00:00+00:00.',
    ],
  ]),
  add_or_update_note: casesFor('add_or_update_note', [
    [
      {
        title: 'Example packing list',
        content: 'Bring a hat, a drink bottle and a snack for the sample outing. '.repeat(8),
      },
      "Note 'Example packing list' has been updated successfully.",
    ],
    [
      {
        title: 'Example shopping list',
        content: '- sample apples\n- sample bread\n- sample milk',
        include_in_prompt: false,
      },
      "Note 'Example shopping list' has been created successfully.",
    ],
    [
      { title: 'Example reading list', content: 'Three invented book titles.' },
      "Note 'Example reading list' has been created successfully.",
    ],
  ]),
  get_note: casesFor('get_note', [
    [
      { title: 'Example packing list' },
      {
        exists: true,
        title: 'Example packing list',
        content: 'Bring a hat, a drink bottle and a snack for the sample outing. '.repeat(6),
        include_in_prompt: true,
      },
    ],
    [
      { title: 'Example memo' },
      {
        exists: true,
        title: 'Example memo',
        content: 'A short invented memo.',
        include_in_prompt: false,
      },
    ],
    [
      { title: 'Example missing note' },
      { exists: false, title: null, content: null, include_in_prompt: null },
    ],
  ]),
  delete_note: casesFor(
    'delete_note',
    ['Example memo', 'Example shopping list'].map((title) => [
      { title },
      { success: true, message: `Note '${title}' deleted successfully.` },
    ])
  ),
  send_message_to_user: casesFor(
    'send_message_to_user',
    repeat(4, (n) => [
      {
        target_chat_id: n,
        message_content: `Hello! This is invented message ${n}. The sample outing starts at ten; please bring a hat, a drink bottle and a snack.`,
      },
      `Message sent successfully to user with Chat ID ${n}.`,
    ])
  ),
  execute_script: casesFor('execute_script', [
    [
      { script: sampleScript(18) },
      JSON.stringify([
        { step: 1, text: 'No "sample" events found.\nTry another path: C:\\sample\\events' },
        { step: 2, text: 'One "sample" event found.' },
      ]),
    ],
    [
      { script: sampleScript(16) },
      [
        'Error: Script execution failed',
        'Traceback (most recent call last):',
        '  <script>:12:5: in <toplevel>',
        'Error: undefined: sample_variable',
      ].join('\n'),
    ],
    [
      { script: 'value = missing_sample_function()\nprint(value)' },
      [
        'Error: Script syntax error',
        '  <script>:1:9: undefined: missing_sample_function',
        'Check the sample script and try again.',
      ].join('\n'),
    ],
  ]),
  cancel_pending_callback: casesFor(
    'cancel_pending_callback',
    callbackTaskIds.map((taskId) => [
      { task_id: taskId },
      `Callback task '${taskId}' cancelled successfully.`,
    ])
  ),
  HassClimateSetTemperature: casesFor('HassClimateSetTemperature', [
    [
      { name: 'Example Heater', temperature: 20 },
      deviceResult('Example Heater', 'climate.example_heater'),
    ],
    [
      { name: 'Example Cooler', temperature: 24 },
      deviceResult('Example Cooler', 'climate.example_cooler'),
    ],
    [
      { name: 'Example Fan', temperature: 22 },
      "Error calling tool 'HassClimateSetTemperature': the example device does not support a target temperature.",
    ],
    [
      { temperature: 21, name: 'Example Heater' },
      deviceResult('Example Heater', 'climate.example_heater'),
    ],
  ]),
  HassTurnOn: casesFor('HassTurnOn', [
    ...repeat(7, (n) => [
      { name: `Example Device ${n}`, domain: ['climate'] },
      deviceResult(`Example Device ${n}`, `climate.example_device_${n}`),
    ]),
    [
      { name: 'Example Unknown Device', domain: ['climate'] },
      "Error calling tool 'HassTurnOn': <MatchFailedError result=MatchTargetsResult(is_match=False, no_match_reason=<MatchFailedReason.NAME: 1>, states=[], no_match_name='Example Unknown Device'), constraints=MatchTargetsConstraints(name='Example Unknown Device', domains=['climate'])>",
    ],
  ]),
  GetLiveContext: casesFor(
    'GetLiveContext',
    [18, 19, 20].map((temperature) => [{}, liveContext(temperature)])
  ),
  get_current_time: casesFor(
    'get_current_time',
    ['01', '02'].map((day) => [
      { timezone: 'Etc/UTC' },
      { timezone: 'Etc/UTC', datetime: `2030-01-${day}T09:00:00+00:00`, is_dst: false },
    ])
  ),
  list_notes: casesFor('list_notes', [
    [{}, "Error executing tool 'list_notes': the sample note store was not found."],
  ]),
  delete_calendar_event: casesFor('delete_calendar_event', [
    [
      { uid: uuid(7), calendar_url: calendarUrl('example-shared') },
      "OK. Event 'Example fair' deleted.",
    ],
    [
      { uid: uuid(8), calendar_url: calendarUrl('example-personal') },
      "OK. Event 'Example fair with a considerably longer sample title' deleted.",
    ],
    [
      { uid: uuid(9), calendar_url: calendarUrl('example-shared') },
      "OK. Event 'Example picnic by the lake' deleted.",
    ],
  ]),
  get_message_history: casesFor('get_message_history', [
    [
      { limit: 5 },
      [
        'Retrieved message history:',
        '[2030-01-01 08:00:00 UTC] User: What is on the sample calendar today?',
        '[2030-01-01 08:00:05 UTC] Assistant: The sample calendar has one example event at ten.',
        '[2030-01-01 08:01:00 UTC] User: Please add an example picnic for tomorrow.',
        '[2030-01-01 08:01:05 UTC] Assistant: Done. The example picnic is on the sample calendar.',
        '[2030-01-01 08:02:00 UTC] User: Thanks!',
      ].join('\n'),
    ],
  ]),
  get_user_documentation_content: casesFor('get_user_documentation_content', [
    [
      { filename: 'USER_GUIDE.md' },
      `# Example User Guide\n\nIf a sample command is not found, an error is shown.\n\n${documentText(40)}`,
    ],
  ]),
};
