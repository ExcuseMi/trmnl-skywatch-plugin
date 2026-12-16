# frozen_string_literal: true

# SkyWatch's tests, run with `trmnlp test` from plugin/ (add `--report report` for a page of every screen).
# The polling url answers with tests/fixtures/skywatch.json: a real sample over Belgium plus a climbing, a
# descending, a ground and a 7700 aircraft. No network. Docs: https://github.com/usetrmnl/trmnlp#testing-plugins
require 'fileutils'
require 'json'
require 'tmpdir'
require 'yaml'

RSpec.describe 'SkyWatch' do
  let(:fixture) { JSON.parse(File.read(File.join(__dir__, 'fixtures', 'skywatch.json'))) }
  let(:mocks) { { 'https://trmnl.bettens.dev/skywatch*' => { json: fixture } } }
  let(:custom_fields) { { 'address' => 'Sint-Lodewijk', 'unit' => 'imperial', 'show_ground' => 'true' } }

  # Every view on TRMNL's devices, a failing API and every select option: no page errors, no leaked values.
  it_behaves_like 'a publishable recipe'

  # The radar as it is: the page each layout sends to the device, compared byte for byte with the one recorded
  # before the cross-section view was added (tests/snapshots/radar-*.html). With the view setting at its default
  # it must not change. Only the per-render random instance id is normalised. (Pixels cannot be compared here:
  # the test browser has no WebGL, so MapLibre draws nothing.) Record again only on purpose: RECORD=1 trmnlp test
  def radar_page(layout, **opts)
    trmnl.render(view: layout, mocks:, custom_fields:, **opts).html.gsub(/inst_[A-Za-z0-9]+/, 'inst_X')
  end

  def match_recorded(name, page)
    path = File.join(__dir__, 'snapshots', "#{name}.html")
    if ENV['RECORD'] == '1' || !File.exist?(path)
      FileUtils.mkdir_p(File.dirname(path))
      File.write(path, page)
    end
    expect(page).to eq(File.read(path)), "#{name}: the radar page differs from tests/snapshots/#{name}.html"
  end

  %w[full half_horizontal half_vertical quadrant].each do |layout|
    it "sends the radar page unchanged (#{layout})" do
      match_recorded("radar-#{layout}", radar_page(layout))
    end
  end

  it 'sends the radar page unchanged in dark mode (full)' do
    match_recorded('radar-full-dark', radar_page('full', dark_mode: true))
  end

  # The framework places the map's town names after each idle, clear of each other but not of our airport codes or
  # aircraft tags. Over Belgium on og_png, "Charleroi" landed on the CRL code: the town name now gives way.
  it 'hides a map town name that would cover an airport code or aircraft tag' do
    screen = trmnl.render(view: 'full', device: 'og_png', mocks:, custom_fields:)
    result = screen.evaluate(<<~JS)
      (function () {
        var ours = [].slice.call(document.querySelectorAll('[id^="sky-airport-cards-"] > div, [id^="sky-cards-"] > div'))
          .map(function (e) { return e.getBoundingClientRect(); }).filter(function (r) { return r.width > 0; });
        var shown = [].slice.call(document.querySelectorAll('.map__label')).filter(function (l) { return l.offsetWidth > 0; });
        var clash = shown.filter(function (l) { var r = l.getBoundingClientRect();
          return ours.some(function (o) { return r.left < o.right && r.right > o.left && r.top < o.bottom && r.bottom > o.top; }); });
        return { shown: shown.length, clash: clash.map(function (l) { return l.textContent; }),
                 hidden: [].slice.call(document.querySelectorAll('.map__label')).filter(function (l) { return l.style.display === 'none'; })
                   .map(function (l) { return l.textContent; }) };
      })()
    JS
    expect(result['clash']).to eq([])
    expect(result['hidden']).to include('Charleroi')
    expect(result['shown']).to be > 5   # only the colliding names go, the rest of the map stays labelled
    expect(screen).to have_no_overlapping_text
  end

  # ---- Cross-section view ---------------------------------------------------------------------------------------
  # No map in this mode, so the pixels are stable and compared (tests/snapshots/<os>/xsection-*.png). The test
  # browser draws the plugin dark (settings.yml dark_mode: yes), so the light variant renders a copy of the plugin
  # with that switched off.
  let(:xs_fields) { custom_fields.merge('view' => 'xsection', 'xs_axis' => 'distance', 'xs_heading' => '90') }

  # light: the plugin copy with dark_mode off. mismatch: a light screen while the plugin setting still says yes.
  def xs_screen(fields, view: 'full', light: false, mismatch: false, mocks: self.mocks, setting_light: false, device: 'og_plus')
    # setting_light: a dark screen class while the plugin setting says light
    return trmnl.render(view:, device:, mocks:, custom_fields: fields, variables: { 'trmnl' => { 'plugin_settings' => { 'dark_mode' => 'no' } } }) if setting_light
    return trmnl.render(view:, device:, mocks:, custom_fields: fields) unless light || mismatch

    Dir.mktmpdir do |dir|
      FileUtils.cp_r([File.join(Dir.pwd, 'src'), File.join(Dir.pwd, '.trmnlp.yml')], dir)
      (mismatch ? %w[src/settings.yml] : %w[src/settings.yml .trmnlp.yml]).each do |f|
        path = File.join(dir, f)
        File.write(path, File.read(path).sub("dark_mode: 'yes'", "dark_mode: 'no'"))
      end
      vars = mismatch ? { 'trmnl' => { 'plugin_settings' => { 'dark_mode' => 'yes' } } } : {}
      trmnl.plugin(dir).render(view:, device:, mocks:, custom_fields: fields, variables: vars)
    end
  end

  def drawn(screen) = screen.all('[data-xs-plane]', visible: :all).map { it['data-xs-plane'] }
  def tagged(screen) = screen.all('[data-xs-tag]', visible: :all).map { it['data-xs-tag'] }

  { 'distance' => {}, 'eastwest' => {}, 'heading' => { 'xs_heading' => '90' } }.each do |axis, extra|
    [false, true].each do |light|
      it "draws the cross-section (#{axis}, #{light ? 'light' : 'dark'})" do
        screen = xs_screen(xs_fields.merge('xs_axis' => axis).merge(extra), light:)
        expect(screen.problems).to be_empty
        expect(screen).to match_snapshot("xsection-#{axis}-#{light ? 'light' : 'dark'}")
      end
    end
  end

  it 'draws and tags the 7700 aircraft' do
    screen = xs_screen(xs_fields)
    expect(drawn(screen)).to include('DLH4AB')
    expect(tagged(screen)).to include('DLH4AB')
    expect(screen).to have_text('MAYDAY')
  end

  # Every tag has its own dashed leader line, and no tag overlaps the provider label or another tag.
  TAG_GEOMETRY_JS = <<~JS.freeze
    (function () {
      var rect = function (e) { var b = e.getBoundingClientRect(); return { l: b.left, t: b.top, r: b.right, b: b.bottom }; };
      var hit = function (a, b) { return a.l < b.r && a.r > b.l && a.t < b.b && a.b > b.t; };
      var tags = Array.prototype.slice.call(document.querySelectorAll('[data-xs-tag]'));
      var leaders = Array.prototype.slice.call(document.querySelectorAll('[data-xs-leader]')).map(function (l) { return l.getAttribute('data-xs-leader'); });
      var label = rect(document.querySelector('.layout[data-chart] .label'));
      var res = { tags: tags.length, noLeader: [], onLabel: [], overlap: [] };
      tags.forEach(function (t, i) {
        var n = t.getAttribute('data-xs-tag'), r = rect(t);
        if (leaders.indexOf(n) < 0) res.noLeader.push(n);
        if (hit(r, label)) res.onLabel.push(n);
        for (var j = i + 1; j < tags.length; j++) if (hit(r, rect(tags[j]))) res.overlap.push(n + '/' + tags[j].getAttribute('data-xs-tag'));
      });
      return res;
    })()
  JS

  %w[distance eastwest heading].each do |axis|
    it "gives every tag a leader line and keeps tags clear of the label and each other (#{axis})" do
      geo = xs_screen(xs_fields.merge('xs_axis' => axis)).evaluate(TAG_GEOMETRY_JS)
      expect(geo['tags']).to be >= 6
      expect(geo['noLeader']).to be_empty
      expect(geo['onLabel']).to be_empty
      expect(geo['overlap']).to be_empty
    end
  end

  it 'keeps every icon below the provider label' do
    screen = xs_screen(xs_fields)
    label_bottom = screen.evaluate("document.querySelector('.layout[data-chart] .label').getBoundingClientRect().bottom")
    tops = screen.evaluate("Array.prototype.map.call(document.querySelectorAll('[data-xs-plane] use'), function (u) { return u.getBoundingClientRect().top; })")
    expect(tops.min).to be >= label_bottom - 8   # the rotated icon's box is a little tighter than its 24 unit square
  end

  it 'turns ground aircraft to face left or right, level' do
    screen = xs_screen(xs_fields.merge('show_ground' => 'true'))
    rot = screen.evaluate("document.querySelector('[data-xs-ground] g').getAttribute('transform')")
    expect(rot).to match(/rotate\((90|-90)\)/)
  end

  it 'draws at most 12 aircraft' do
    screen = xs_screen(xs_fields)
    expect(drawn(screen).size).to be_between(1, 12)
  end

  it 'draws ground aircraft on the strip only with show_ground' do
    on = xs_screen(xs_fields.merge('show_ground' => 'true'))
    off = xs_screen(xs_fields.merge('show_ground' => 'false'))
    expect(on.all('[data-xs-ground]', visible: :all).size).to eq(1)
    expect(off.all('[data-xs-ground]', visible: :all).size).to eq(0)
  end

  it 'dims aircraft far from the heading line instead of dropping them' do
    screen = xs_screen(xs_fields.merge('xs_axis' => 'heading', 'xs_heading' => '90'))
    dimmed = screen.all('[data-xs-dim]', visible: :all).map { it['data-xs-plane'] }
    expect(dimmed).not_to be_empty
    expect(tagged(screen) & dimmed).to be_empty
    expect(dimmed).not_to include('DLH4AB')   # the 7700 aircraft is never dimmed
    expect(tagged(screen)).to include('DLH4AB')
  end

  %w[full half_horizontal half_vertical quadrant].each do |layout|
    next if layout == 'full'

    it "keeps the radar on the #{layout} layout when the cross-section is chosen" do
      page = trmnl.render(view: layout, mocks:, custom_fields: xs_fields).html.gsub(/inst_[A-Za-z0-9]+/, 'inst_X')
      expect(page).to eq(File.read(File.join(__dir__, 'snapshots', "radar-#{layout}.html")))
    end
  end

  # ---- Closest aircraft panel -----------------------------------------------------------------------------------
  # Off by default: the radar guard and the cross-section snapshots above cover "nothing changes". The radar draws
  # no pixels here (no WebGL) but the panel is plain HTML, so its text is asserted; the cross-section is compared
  # as pixels. The fixture's closest airborne aircraft is RYR8CL (5.5 nm, climbing); fetched_at is 20:16 UTC and the
  # test user's offset makes that 8:16 PM.
  let(:cd_fields) { custom_fields.merge('closest_details' => 'true') }

  def only(*flights, **change)
    data = JSON.parse(File.read(File.join(__dir__, 'fixtures', 'skywatch.json')))
    data['data']['ac'] = data['data']['ac'].select { flights.include?(it['flight']) }.map { |a| a.merge(change.transform_keys(&:to_s)) }
    { 'https://trmnl.bettens.dev/skywatch*' => { json: data } }
  end

  def panel(fields, view: 'full', mocks: self.mocks)
    trmnl.render(view:, mocks:, custom_fields: fields).then do |screen|
      screen.has_css?('[data-closest-panel]', visible: :all) ? screen.find('[data-closest-panel]', visible: :all).text(:all).strip : nil
    end
  end

  # The fixture's dest_dist_nm must be the true distance from the aircraft to its destination airport.
  DESTINATIONS = { 'BCN' => [41.2971, 2.0785], 'BRU' => [50.9014, 4.4844], 'LHR' => [51.4706, -0.4619] }.freeze

  def haversine_nm(lat1, lon1, lat2, lon2)
    rad = Math::PI / 180
    a = Math.sin((lat2 - lat1) * rad / 2)**2 + Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin((lon2 - lon1) * rad / 2)**2
    2 * 3440.065 * Math.asin(Math.sqrt(a))
  end

  it 'has true dest_dist_nm values in the fixture' do
    with_dist = fixture['data']['ac'].select { it['dest_dist_nm'] }
    expect(with_dist.size).to be >= 3
    with_dist.each do |a|
      lat, lon = DESTINATIONS.fetch(a['dest'])
      expect(a['dest_dist_nm']).to be_within(2).of(haversine_nm(a['lat'], a['lon'], lat, lon)), a['flight']
    end
  end

  it 'shows no panel by default, in either view' do
    expect(panel(custom_fields)).to be_nil
    expect(panel(custom_fields.merge('view' => 'xsection'))).to be_nil
  end

  %w[radar xsection].each do |mode|
    it "shows the closest airborne aircraft in the #{mode} view" do
      text = panel(cd_fields.merge('view' => mode))
      expect(text).to include('RYR8CL', 'Boeing 737-800', '6200 ft', '248 kt', '1800 fpm', '5.5 nm NW', 'CRL', 'BCN', 'Climbing', 'EI-DHS')
    end
  end

  # Issue #2: the backend drops a route that doesn't fit the aircraft's position (origin, dest, progress and
  # dest_dist_nm all absent). The panel then keeps the aircraft but shows no route line, bar, distance or ETA.
  it 'shows the aircraft without route, progress or ETA when the backend dropped its route' do
    data = JSON.parse(File.read(File.join(__dir__, 'fixtures', 'skywatch.json')))
    data['data']['ac'].each { |a| a.except!('origin', 'dest', 'progress', 'dest_dist_nm') if a['flight'] == 'RYR8CL' }
    %w[radar xsection].each do |mode|
      text = panel(cd_fields.merge('view' => mode), mocks: { 'https://trmnl.bettens.dev/skywatch*' => { json: data } })
      expect(text).to include('RYR8CL', '6200 ft', 'Climbing')
      expect(text).not_to include('CRL', 'BCN', '→', 'to go', 'ETA')
    end
  end

  it 'shows metres, km, km/h and m/s in metric' do
    text = panel(cd_fields.merge('unit' => 'metric'))
    expect(text).to include('1890 m', '459 km/h', '9.1 m/s', '10.1 km', '1069 km to go')
    expect(text).not_to include(' ft', ' kt', ' nm', 'fpm')
    expect(text).to include('ETA 22:36')
  end

  it 'picks a ground aircraft only when nothing is airborne' do
    expect(panel(cd_fields, mocks: only('', 'RYR8CL'))).to include('RYR8CL')
    text = panel(cd_fields, mocks: only(''))
    expect(text).to include('GND', 'On the ground')
  end

  it 'names the flight phase' do
    expect(panel(cd_fields, mocks: only('RYR8CL'))).to include('Climbing')
    expect(panel(cd_fields, mocks: only('DLH4AB'))).to include('Descending')
    expect(panel(cd_fields, mocks: only('BEL7MZ'))).to include('Approach')
    expect(panel(cd_fields, mocks: only('BEL7MZ', progress: 0.2, dest_dist_nm: 25))).to include('Approach')   # near the destination, not far along
    expect(panel(cd_fields, mocks: only('BEL7MZ', progress: 0.2, dest_dist_nm: 80))).to include('Descending')
    expect(panel(cd_fields, mocks: only('RYR8CL', alt_baro: 1500))).to include('Taking off')
    expect(panel(cd_fields, mocks: only('IBE0603'))).to include('Cruising')
  end

  it 'shows the distance left and the ETA from fetched_at, only above 50 kt' do
    text = panel(cd_fields, mocks: only('BEL7MZ'))
    expect(text).to include('35.1 nm to go', 'ETA 8:28 PM')   # 35.1 nm at 180 kt is 11.7 minutes after 8:16:32 PM
    slow = panel(cd_fields, mocks: only('BEL7MZ', gs: 40))
    expect(slow).to include('35.1 nm to go')
    expect(slow).not_to include('ETA')
  end

  it 'flags an emergency squawk at the top of the panel' do
    expect(panel(cd_fields, mocks: only('DLH4AB'))).to start_with('MAYDAY')
  end

  it 'ignores the setting on the smaller layouts' do
    %w[half_horizontal half_vertical quadrant].each do |layout|
      page = trmnl.render(view: layout, mocks:, custom_fields: cd_fields).html.gsub(/inst_[A-Za-z0-9]+/, 'inst_X')
      expect(page).to eq(File.read(File.join(__dir__, 'snapshots', "radar-#{layout}.html")))
    end
  end

  [false, true].each do |light|
    it "draws the panel in the cross-section (#{light ? 'light' : 'dark'})" do
      screen = xs_screen(xs_fields.merge('closest_details' => 'true'), light:)
      expect(screen.problems).to be_empty
      expect(screen).to match_snapshot("xsection-closest-#{light ? 'light' : 'dark'}")
    end
  end

  it 'marks the closest aircraft on the chart and keeps tags off the panel' do
    screen = xs_screen(xs_fields.merge('closest_details' => 'true'))
    expect(screen.all('[data-closest-marker]', visible: :all).size).to eq(1)
    hit = screen.evaluate(<<~JS)
      (function () {
        var p = document.querySelector('[data-closest-panel]').getBoundingClientRect();
        return Array.prototype.some.call(document.querySelectorAll('[data-xs-tag]'), function (t) {
          var b = t.getBoundingClientRect();
          return b.left < p.right && b.right > p.left && b.top < p.bottom && b.bottom > p.top;
        });
      })()
    JS
    expect(hit).to be(false)
  end

  # settings.yml: every conditional_validation names a value its field offers and fields that exist.
  it 'has consistent conditional custom fields' do
    fields = YAML.safe_load_file(File.join(__dir__, '..', 'src', 'settings.yml'))['custom_fields']
    by_key = fields.to_h { [it['keyname'], it] }
    conditions = fields.select { it['conditional_validation'] }
    expect(conditions).not_to be_empty
    conditions.each do |field|
      offered = Array(field['options']).map { it.is_a?(Hash) ? it.values.first.to_s : it.to_s }
      field['conditional_validation'].each do |rule|
        expect(offered).to include(rule['when'].to_s), "#{field['keyname']}: no option #{rule['when'].inspect}"
        rule['hidden'].each { |k| expect(by_key).to have_key(k), "#{field['keyname']} hides unknown field #{k}" }
      end
    end
  end

  # A hidden field keeps its old value: the heading is ignored unless the axis is "heading".
  it 'ignores a stale heading when the axis is not heading' do
    a = xs_screen(xs_fields.merge('xs_axis' => 'eastwest', 'xs_heading' => '45')).evaluate("document.querySelector('[data-chart] svg').innerHTML.length")
    b = xs_screen(xs_fields.merge('xs_axis' => 'eastwest', 'xs_heading' => '200')).evaluate("document.querySelector('[data-chart] svg').innerHTML.length")
    expect(a).to eq(b)
  end

  # The axis end labels are a pure function of the axis and the heading.
  it 'labels the ends of the axis with compass directions' do
    screen = xs_screen(xs_fields)
    ends = ->(axis, hdg) { screen.evaluate("window.skyAxisEndLabels(#{axis.to_json}, #{hdg})") }
    expect(ends.call('eastwest', 0)).to eq('left' => 'W', 'right' => 'E')
    expect(ends.call('distance', 0)).to be_nil
    { 45 => ["SW 225\u00b0", "045\u00b0 NE"], 90 => ["W 270\u00b0", "090\u00b0 E"],
      225 => ["NE 045\u00b0", "225\u00b0 SW"] }.each do |hdg, (left, right)|
      expect(ends.call('heading', hdg)).to eq('left' => left, 'right' => right)
    end
    expect(ends.call('heading', 0)).to eq('left' => "S 180\u00b0", 'right' => "000\u00b0 N")
  end

  it 'draws W and E on the east-west axis and the heading ends on the heading axis' do
    ew = xs_screen(xs_fields.merge('xs_axis' => 'eastwest'))
    expect(ew).to have_text('W').and have_text('E')
    hd = xs_screen(xs_fields.merge('xs_axis' => 'heading', 'xs_heading' => '45'))
    expect(hd).to have_text("SW 225\u00b0").and have_text("045\u00b0 NE")
    expect(xs_screen(xs_fields)).to have_text('all directions')
  end

  # The panel's text must be readable on its card, in the radar (no map needed) and the cross-section, light and dark.
  PANEL_COLORS_JS = <<~JS.freeze
    (function () {
      var panel = document.querySelector('[data-closest-panel]');
      var bg = getComputedStyle(panel).backgroundColor;
      var pick = function (sel) { return Array.prototype.slice.call(panel.querySelectorAll(sel)); };
      var texts = pick('.title').concat(pick('.value'), pick('.description'), pick('.label'));
      return { bg: bg, same: texts.filter(function (e) { return e.textContent.trim() && getComputedStyle(e).color === bg; }).map(function (e) { return e.textContent; }),
               count: texts.length };
    })()
  JS

  %w[radar xsection].product([:dark, :light, :mismatch]).each do |mode, look|
    it "keeps the panel text readable (#{mode}, #{look})" do
      res = xs_screen(cd_fields.merge('view' => mode), light: look == :light, mismatch: look == :mismatch).evaluate(PANEL_COLORS_JS)
      expect(res['count']).to be >= 8
      expect(res['same']).to be_empty
    end
  end

  # The axis mapping is one pure function: break at 15 nm / 30 km on the half point, radius on the edge, monotonic.
  it 'maps distance to the axis with the break at 15 nm or 30 km' do
    screen = xs_screen(xs_fields)
    %w[false true].each do |km|
      ax = screen.evaluate("(function () { var a = window.skyMakeAxis(50, #{km}); return { brk: a.breakNm, half: a.gx(a.breakNm), edge: a.gx(50), zero: a.gx(0), over: a.gx(80), ticks: a.ticksNm, steps: Array.from({ length: 101 }, function (_, i) { return a.gx(i * 0.5); }) }; })()")
      expect(ax['brk']).to be_within(0.01).of(km == 'true' ? 30 / 1.852 : 15)
      expect(ax['half']).to be_within(1e-9).of(0.5)
      expect([ax['zero'], ax['edge'], ax['over']]).to eq([0, 1, 1])
      expect(ax['steps'].each_cons(2).all? { |a, b| b >= a }).to be(true)
      expect(ax['ticks'].each_cons(2).all? { |a, b| b > a }).to be(true)
      expect(ax['ticks'].last).to be_within(0.01).of(50)
      expect(ax['ticks'].map { it.round(2) }).to include(ax['brk'].round(2))
    end
    imperial = screen.evaluate('window.skyMakeAxis(50, false).ticksNm')
    metric = screen.evaluate('window.skyMakeAxis(50, true).ticksNm.map(function (t) { return Math.round(t * 1.852); })')
    expect(imperial).to eq([0, 5, 10, 15, 20, 30, 40, 50])
    expect(metric).to eq([0, 10, 20, 30, 40, 60, 80, 93])
  end

  # The clock format is its own choice, not derived from the units.
  it 'shows the ETA in 12 h with metric units and in 24 h with imperial units when asked' do
    metric12 = panel(cd_fields.merge('unit' => 'metric', 'time_format' => '12h'), mocks: only('BEL7MZ'))
    expect(metric12).to include('ETA 8:28 PM')
    imperial24 = panel(cd_fields.merge('time_format' => '24h'), mocks: only('BEL7MZ'))
    expect(imperial24).to include('ETA 20:28')
    expect(panel(cd_fields.merge('unit' => 'metric'), mocks: only('BEL7MZ'))).to include('ETA 20:28')   # auto follows the units
  end

  # ---- Sun and moon -----------------------------------------------------------------------------------------------
  # The positions are computed in the page. References: the sun's noon elevation is 90 - latitude + declination
  # (declination 23.44 deg at a solstice); the moon values are the worked example 47.a of Meeus, Astronomical
  # Algorithms (1992-04-12 0h TD: lambda 133.1627, beta -3.2291, distance 368409.7 km, RA 134.6885, Dec 13.7684).
  def astro(expr) = xs_screen(xs_fields).evaluate(expr)

  it 'computes the sun for two fixed times and places' do
    london = astro("window.skyAstro.sun(Date.UTC(2024, 5, 21, 12, 0, 0), 51.5074, -0.1278)")
    expect(london['elev']).to be_within(0.5).of(61.9)
    expect(london['az']).to be_within(1.5).of(179.3)   # 1.3 minutes before solar noon
    new_york = astro("window.skyAstro.sun(Date.UTC(2024, 11, 21, 17, 0, 0), 40.7128, -74.0060)")
    expect(new_york['elev']).to be_within(0.5).of(25.85)
    expect(new_york['az']).to be_within(2).of(181.5)
    # 3 November: the equation of time is +16.4 minutes, so noon came at 11:43 UTC and 12:00 is 17 minutes after it
    november = astro("window.skyAstro.sun(Date.UTC(2024, 10, 3, 12, 0, 0), 51.5074, -0.1278)")
    expect(november['elev']).to be_within(0.5).of(23.3)
    expect(november['az']).to be_within(1.2).of(184.4)
    midnight = astro("window.skyAstro.sun(Date.UTC(2024, 5, 21, 0, 0, 0), 51.5074, -0.1278)")
    expect(midnight['elev']).to be < -10
  end

  it 'computes the moon like the Meeus worked example' do
    m = astro('window.skyAstro.moonEcliptic(2448724.5)')
    expect(m['lon']).to be_within(0.3).of(133.1627)
    expect(m['lat']).to be_within(0.3).of(-3.2291)
    expect(m['dist']).to be_within(1500).of(368_409.7)
    ms = astro('(2448724.5 - 2440587.5) * 86400000')
    pos = astro("window.skyAstro.moon(#{ms}, 0, 0)")
    expect(pos['ra']).to be_within(0.4).of(134.6885)
    expect(pos['dec']).to be_within(0.3).of(13.7684)
  end

  it 'gives the moon phase for a full, a new and a quarter moon' do
    phase = ->(y, mo, d, h, mi) { astro("window.skyAstro.phase(Date.UTC(#{y}, #{mo - 1}, #{d}, #{h}, #{mi}, 0))") }
    expect(phase.call(2024, 6, 22, 1, 8)['fraction']).to be > 0.99
    expect(phase.call(2024, 6, 6, 12, 38)['fraction']).to be < 0.01
    quarter = phase.call(2024, 6, 14, 5, 18)
    expect(quarter['fraction']).to be_within(0.04).of(0.5)
    expect(quarter['waxing']).to be(true)
    expect(phase.call(2024, 6, 28, 21, 53)['waxing']).to be(false)   # last quarter
  end

  def with_fetched(stamp)
    data = JSON.parse(File.read(File.join(__dir__, 'fixtures', 'skywatch.json')))
    data['data']['fetched_at_utc'] = stamp
    { 'https://trmnl.bettens.dev/skywatch*' => { json: data } }
  end

  let(:sm_fields) { xs_fields.merge('xs_sun_moon' => 'true') }
  let(:noon) { with_fetched('2026-09-01T12:00:00+00:00') }

  it 'draws nothing for the sun and moon by default' do
    expect(xs_screen(xs_fields, mocks: noon).all('[data-xs-body]', visible: :all)).to be_empty
  end

  it 'draws the sun as an icon with elevation and bearing, and no line of sight' do
    screen = xs_screen(sm_fields, mocks: noon)
    expect(screen.all('[data-xs-sightline]', visible: :all)).to be_empty
    expect(screen.all('[data-xs-body="sun"]', visible: :all).size).to eq(1)
    expect(screen.find('[data-xs-body-label="sun"]', visible: :all).text(:all)).to match(/\A\d+\u00b0 [NESW]{1,3}\z/)
  end

  it 'shows the rising time when the sun is below the horizon, in the chosen clock format' do
    # sunrise at 50.8 N 3.4 E on 2 September is about 05:00 UTC (the center of the disc crosses the horizon a few minutes later)
    night = xs_screen(sm_fields)
    expect(night.all('[data-xs-sightline]', visible: :all)).to be_empty
    expect(night.all('[data-xs-body="sun"]', visible: :all).size).to eq(1)
    expect(night.find('[data-xs-body-label="sun"]', visible: :all).text(:all)).to match(/\Arises 5:(0|1)\d AM\z/)   # imperial: auto is 12 h
    metric = xs_screen(sm_fields.merge('unit' => 'metric'))
    expect(metric.find('[data-xs-body-label="sun"]', visible: :all).text(:all)).to match(/\Arises 05:(0|1)\d\z/)
    twenty_four = xs_screen(sm_fields.merge('time_format' => '24h'))
    expect(twenty_four.find('[data-xs-body-label="sun"]', visible: :all).text(:all)).to match(/\Arises 05:(0|1)\d\z/)
  end

  it 'keeps tags off the sun and moon labels' do
    screen = xs_screen(sm_fields, mocks: noon)
    hit = screen.evaluate(<<~JS)
      (function () {
        var labels = Array.prototype.slice.call(document.querySelectorAll('[data-xs-body-label], [data-xs-body]'));
        return Array.prototype.some.call(document.querySelectorAll('[data-xs-tag]'), function (t) {
          var b = t.getBoundingClientRect();
          return labels.some(function (l) { var r = l.getBoundingClientRect(); return b.left < r.right && b.right > r.left && b.top < r.bottom && b.bottom > r.top; });
        });
      })()
    JS
    expect(hit).to be(false)
  end

  [[false, 'day', :noon], [true, 'day', :noon], [false, 'night', nil], [true, 'night', nil]].each do |light, name, mk|
    it "draws the sun and moon (#{name}, #{light ? 'light' : 'dark'})" do
      screen = xs_screen(sm_fields, light:, mocks: mk ? noon : mocks)
      expect(screen.problems).to be_empty
      expect(screen).to match_snapshot("xsection-sunmoon-#{name}-#{light ? 'light' : 'dark'}")
    end
  end

  # ---- Towns and the Innsbruck example ----------------------------------------------------------------------------------------
  def innsbruck_mocks
    data = JSON.parse(File.read(File.join(__dir__, 'fixtures', 'skywatch-innsbruck.json')))
    { 'https://trmnl.bettens.dev/skywatch*' => { json: data } }
  end

  let(:inn_fields) { { 'address' => 'Innsbruck', 'unit' => 'metric', 'show_ground' => 'true', 'view' => 'xsection', 'xs_axis' => 'distance' } }

  TOWN_GEOMETRY_JS = <<~JS.freeze
    (function () {
      var rect = function (e) { var b = e.getBoundingClientRect(); return { l: b.left, t: b.top, r: b.right, b: b.bottom }; };
      var hit = function (a, b) { return a.l < b.r && a.r > b.l && a.t < b.b && a.b > b.t; };
      var towns = Array.prototype.slice.call(document.querySelectorAll('[data-xs-town]'));
      var tags = Array.prototype.slice.call(document.querySelectorAll('[data-xs-tag]'));
      var res = { names: towns.map(function (t) { return t.getAttribute('data-xs-town'); }), overlap: [], onTag: [] };
      towns.forEach(function (a, i) {
        for (var j = i + 1; j < towns.length; j++) if (hit(rect(a), rect(towns[j]))) res.overlap.push(a.getAttribute('data-xs-town'));
        tags.forEach(function (g) { if (hit(rect(a), rect(g))) res.onTag.push(a.getAttribute('data-xs-town')); });
      });
      return res;
    })()
  JS

  %w[distance eastwest heading].each do |axis|
    it "names towns on the ground strip without overlaps and at most six (#{axis})" do
      geo = xs_screen(xs_fields.merge('xs_axis' => axis)).evaluate(TOWN_GEOMETRY_JS)
      expect(geo['names'].size).to be_between(3, 6)
      expect(geo['overlap']).to be_empty
      expect(geo['onTag']).to be_empty
    end
  end

  it 'lists the most populous towns first and can switch towns off' do
    names = xs_screen(xs_fields).evaluate(TOWN_GEOMETRY_JS)['names']
    expect(names.first).to eq('Gent')
    expect(xs_screen(xs_fields.merge('xs_cities' => 'false')).all('[data-xs-town]', visible: :all)).to be_empty
  end

  it 'keeps towns off the heading axis when they are far across the track' do
    east_west = xs_screen(xs_fields.merge('xs_axis' => 'eastwest')).evaluate(TOWN_GEOMETRY_JS)['names']
    along = xs_screen(xs_fields.merge('xs_axis' => 'heading', 'xs_heading' => '90')).evaluate(TOWN_GEOMETRY_JS)['names']
    expect(east_west).to include('Brugge')       # 23 nm north of home
    expect(along).not_to include('Brugge')       # outside a third of the radius across the track
  end

  { 'distance' => 'distance', 'eastwest' => 'eastwest' }.each do |axis, _|
    [false, true].each do |light|
      it "draws the Innsbruck example (#{axis}, #{light ? 'light' : 'dark'})" do
        screen = xs_screen(inn_fields.merge('xs_axis' => axis), light:, mocks: innsbruck_mocks)
        expect(screen.problems).to be_empty
        expect(screen).to match_snapshot("xsection-innsbruck-#{axis}-#{light ? 'light' : 'dark'}")
      end
    end
  end

  # Rise and set times (upper limb, standard refraction) against two references: the sunrise-sunset.org API
  # (api.sunrise-sunset.org/json, formatted=0, fetched 2026-10-14; its own tables run up to about 2 minutes off the
  # precise values) and PyEphem 4 (VSOP87, pressure 1010 mbar, 10 C), which gives the precise times. Tolerance: 1 minute
  # of PyEphem, 2.5 minutes of the published table.
  it 'finds sunrise and sunset like published tables' do
    screen = xs_screen(xs_fields)
    cases = [
      ['Belgium 2026-09-01', 50.82, 3.37, '2026-09-01T00:00:00Z', %w[2026-09-01T04:58:48Z 2026-09-01T18:34:15Z], %w[2026-09-01T04:59:42Z 2026-09-01T18:32:19Z]],
      ['New York 2024-12-21', 40.7128, -74.0060, '2024-12-21T00:00:00Z', %w[2024-12-21T12:15:14Z 2024-12-21T21:33:38Z], %w[2024-12-21T12:16:23Z 2024-12-21T21:32:27Z]],
      ['Sydney 2024-06-21', -33.8688, 151.2093, '2024-06-20T12:00:00Z', %w[2024-06-20T20:58:40Z 2024-06-21T06:55:19Z], %w[2024-06-20T20:59:45Z 2024-06-21T06:54:15Z]]
    ]
    cases.each do |name, lat, lon, from, table, ephem|
      [true, false].each_with_index do |rising, i|
        got = screen.evaluate("window.skyAstro.nextCrossing('sun', Date.parse(#{from.to_json}), #{lat}, #{lon}, #{rising}) / 1000").to_f
        label = "#{name} #{rising ? 'sunrise' : 'sunset'}"
        expect(got).to be_within(60).of(Time.iso8601(ephem[i]).to_f), "#{label} vs PyEphem"
        expect(got).to be_within(150).of(Time.iso8601(table[i]).to_f), "#{label} vs sunrise-sunset.org"
      end
    end
  end

  # A ground aircraft shows no speed at 0 kt, and keeps it while taxiing.
  it 'drops the speed of a stationary ground aircraft in the tag and the panel' do
    still = xs_screen(xs_fields.merge('show_ground' => 'true'), mocks: only('', gs: 0))
    expect(still.find('[data-xs-tag="OO-JAN"]', visible: :all).text(:all)).to include('GND')
    expect(still.find('[data-xs-tag="OO-JAN"]', visible: :all).text(:all)).not_to include('kt')
    expect(panel(cd_fields, mocks: only('', gs: 0))).not_to include('0 kt')
    taxi = xs_screen(xs_fields.merge('show_ground' => 'true'), mocks: only('', gs: 12))
    expect(taxi.find('[data-xs-tag="OO-JAN"]', visible: :all).text(:all)).to include('GND 12 kt')
    expect(panel(cd_fields, mocks: only('', gs: 12))).to include('12 kt')
  end

  # The ground is a lighter tone than a solid tint: a dot pattern covers a fraction of the pixels, and the top edge
  # of the strip stays a solid line. Measured on the 2-bit picture in light mode (the old fill was a solid grey).
  it 'fills the ground with a light dot pattern and keeps the strip edge solid' do
    screen = xs_screen(inn_fields.merge('xs_axis' => 'eastwest'), light: true, mocks: innsbruck_mocks)
    pixels = MiniMagick::Image.open(screen.png_path).get_pixels
    strip = screen.evaluate("(function () { var b = document.querySelector('[data-xs-strip]').getBoundingClientRect(), s = document.querySelector('[data-chart] svg').getBoundingClientRect(); return { l: b.left, t: b.top - s.top + s.top, r: b.right, b: b.bottom }; })()")
    ys = ((strip['t'] + 4).round..(strip['b'] - 3).round).to_a
    xs = (120..180).to_a                              # clear of town names and the break marks
    values = ys.flat_map { |y| xs.map { |x| pixels[y][x][0] } }
    non_white = values.count { it < 250 }.to_f / values.size
    expect(non_white).to be_between(0.1, 0.5)        # a solid grey would be near 1.0
    edge = xs.map { |x| pixels[strip['t'].round][x][0] }
    expect(edge.count { it < 60 }.to_f / edge.size).to be >= 0.9   # the field line is solid black
  end

  # The ground looks the same across the whole width: the inner zone's shading must not show through the dots.
  %w[distance eastwest heading].product([false, true]).each do |axis, light|
    it "has the same ground density in the inner and outer zone (#{axis}, #{light ? 'light' : 'dark'})" do
      screen = xs_screen(inn_fields.merge('xs_axis' => axis, 'xs_heading' => '90'), light:, mocks: innsbruck_mocks)
      pixels = MiniMagick::Image.open(screen.png_path).get_pixels
      strip = screen.evaluate("(function () { var b = document.querySelector('[data-xs-strip]').getBoundingClientRect(); return { b: b.bottom, l: b.left, r: b.right }; })()")
      ys = ((strip['b'] - 14).round..(strip['b'] - 3).round).to_a
      centre = (strip['l'] + strip['r']) / 2
      inner, outer = axis == 'distance' ? [(150..250), (550..650)] : [((centre + 20).round..(centre + 120).round), (650..750)]
      density = lambda do |xs|
        values = ys.flat_map { |y| xs.map { |x| pixels[y][x][0] } }
        values.count { |v| light ? v < 250 : v > 5 }.to_f / values.size
      end
      a = density.call(inner)
      b = density.call(outer)
      expect([a, b].max).to be > 0.05              # there are dots
      expect([a, b].max).to be <= 0.18 unless light  # dark mode: sparser dots, a calm ground (the first pattern covered 25 %)
      expect((a - b).abs / [a, b].max).to be <= 0.2, "inner #{a.round(2)} outer #{b.round(2)}"
    end
  end

  # ---- Panel corner choice and the inner-zone tint ----------------------------------------------------------------
  # The panel never covers the closest aircraft (icon, ring, tag): it takes the corner that leaves it clear, then the
  # one covering the fewest other aircraft, then top left. window.__skyPanel is a test hook with the panel's rectangle
  # and the closest aircraft's position (in the chart's own pixels).
  def clear_of_panel?(hook, pad)
    rect = hook['rect']
    pt = hook['pt']
    !(pt['x'] > rect['x'] - pad && pt['x'] < rect['x'] + rect['w'] + pad && pt['y'] > rect['y'] - pad && pt['y'] < rect['y'] + rect['h'] + pad)
  end

  it 'keeps the panel off the closest aircraft in the cross-section, and its ring and tag uncovered' do
    # 4.2 nm north of home at FL230: under the top-left corner in the distance view
    near = only('DLH4AB', lat: 50.8921, lon: 3.3749, alt_baro: 23000, squawk: '1000', baro_rate: 0)
    screen = xs_screen(xs_fields.merge('closest_details' => 'true', 'xs_axis' => 'distance'), mocks: near)
    hook = screen.evaluate('window.__skyPanel')
    expect(clear_of_panel?(hook, 34)).to be(true)
    overlap = screen.evaluate(<<~JS)
      (function () {
        var p = document.querySelector('[data-closest-panel]').getBoundingClientRect();
        var hit = function (e) { var b = e.getBoundingClientRect(); return b.left < p.right && b.right > p.left && b.top < p.bottom && b.bottom > p.top; };
        var marker = document.querySelector('[data-closest-marker]'), tag = document.querySelector('[data-xs-tag]');
        return { marker: !!marker && hit(marker), tag: !!tag && hit(tag), hasTag: !!tag, hasMarker: !!marker };
      })()
    JS
    expect(overlap).to eq('marker' => false, 'tag' => false, 'hasTag' => false, 'hasMarker' => true)   # the panel replaces its tag
  end

  it 'keeps the panel off the closest aircraft on the radar too' do
    # one aircraft to the north-west: auto zoom puts it near the top left, where the panel used to go
    far = only('DLH4AB', lat: 51.15, lon: 2.85, alt_baro: 23000, squawk: '1000')
    screen = trmnl.render(view: 'full', mocks: far, custom_fields: custom_fields.merge('closest_details' => 'true'))
    hook = screen.evaluate('window.__skyPanel')
    expect(hook['pt']).not_to be_nil
    expect(clear_of_panel?(hook, 24)).to be(true)
  end

  it 'picks a radar corner that leaves the closest aircraft clear even when the other corners are busier' do
    # the closest aircraft sits in the top-left corner (800 x 400); every other corner holds two more aircraft, so counting
    # aircraft alone would choose the top left and cover it
    screen = xs_screen(xs_fields.merge('closest_details' => 'true'))
    res = screen.evaluate(<<~JS)
      (function () {
        var mk = function (lat, px, py) { return { lat: lat, lon: 3.3749, alt_baro: 20000, flight: 'P' + px + '_' + py, t: 'A320', px: px, py: py }; };
        var planes = [mk(50.85, 120, 90), mk(51.8, 90, 330), mk(51.8, 150, 340), mk(51.8, 650, 330), mk(51.8, 700, 340), mk(51.8, 690, 120), mk(51.8, 740, 110)];
        var host = document.querySelector('[data-chart]');
        var r = window.skyClosestPanel({ container: host, planes: planes, centerLat: 50.8221, centerLon: 3.3749, unit: 'imperial', darkMode: true, labelFont: 'monospace',
          routeHidden: false, fieldElev: 0, localNow: 0, clock12: true, mode: 'radar', W: 800, H: 400, project: function (q) { return { x: q.px, y: q.py }; } });
        var hook = window.__skyPanel;
        var roots = host.querySelectorAll('[data-closest-panel]'); host.removeChild(roots[roots.length - 1]);
        return hook;
      })()
    JS
    expect(clear_of_panel?(res, 24)).to be(true)
  end

  it 'tints the inner zone only just noticeably, in light and dark' do
    [false, true].each do |light|
      screen = xs_screen(xs_fields, light:)
      fill = screen.evaluate("document.querySelector('[data-xs-zone]').getAttribute('fill')")
      level = fill[1, 2].to_i(16)
      background = light ? 255 : 0
      expect((level - background).abs).to be_between(1, 13), "#{light ? 'light' : 'dark'} tint #{fill}"   # at most about 5 % of the range
    end
  end

  # The panel's colours come from the dark_mode setting only, never from the screen class (TRMNL's preview and the
  # device set that class differently). Radar: white panel, black text, always. Cross-section: black with white text
  # in dark mode, white with black text in light mode.
  PANEL_LOOK_JS = <<~JS.freeze
    (function () {
      var panel = document.querySelector('[data-closest-panel]');
      return { bg: getComputedStyle(panel).backgroundColor, text: getComputedStyle(panel.querySelector('.title')).color };
    })()
  JS

  WHITE = 'rgb(255, 255, 255)'.freeze
  BLACK = 'rgb(0, 0, 0)'.freeze

  { 'radar' => { dark: [WHITE, BLACK], light: [WHITE, BLACK] },
    'xsection' => { dark: [BLACK, WHITE], light: [WHITE, BLACK] } }.each do |mode, looks|
    {
      [:dark, :dark] => {},                                 # setting dark, screen class dark
      [:dark, :light] => { mismatch: true },                # setting dark, screen class light
      [:light, :light] => { light: true },                  # setting light, screen class light
      [:light, :dark] => { setting_light: true }            # setting light, screen class dark
    }.each do |(setting, klass), opts|
      it "colours the #{mode} panel from the #{setting} setting, whatever the #{klass} screen class says" do
        look = xs_screen(cd_fields.merge('view' => mode), **opts).evaluate(PANEL_LOOK_JS)
        expect([look['bg'], look['text']]).to eq(looks.fetch(setting))
      end
    end
  end

  # The closest aircraft has no tag: a solid connector, in the panel's border colour, joins its ring to the panel.
  it 'joins the closest aircraft to its panel with a connector instead of a tag' do
    screen = xs_screen(cd_fields.merge('view' => 'xsection'))
    expect(screen.all('[data-xs-tag="RYR8CL"]', visible: :all)).to be_empty                 # the closest aircraft: no tag card
    expect(screen.all('[data-xs-tag]', visible: :all).size).to be >= 5                       # the others keep theirs
    res = screen.evaluate(<<~JS)
      (function () {
        var line = document.querySelector('[data-closest-connector]'), hook = window.__skyPanel;
        var svg = document.querySelector('[data-chart] svg').getBoundingClientRect();
        var a = ['x1', 'y1', 'x2', 'y2'].map(function (k) { return parseFloat(line.getAttribute(k)); });
        var r = hook.rect;
        var nx = Math.min(Math.max(a[2], r.x), r.x + r.w), ny = Math.min(Math.max(a[3], r.y), r.y + r.h);
        var tags = Array.prototype.map.call(document.querySelectorAll('[data-xs-tag]'), function (e) { var b = e.getBoundingClientRect(); return { x: b.left - svg.left, y: b.top - svg.top, w: b.width, h: b.height }; });
        var crossing = tags.filter(function (g) {
          for (var k = 0; k <= 1; k += 0.01) { var x = a[0] + (a[2] - a[0]) * k, y = a[1] + (a[3] - a[1]) * k; if (x > g.x && x < g.x + g.w && y > g.y && y < g.y + g.h) return true; }
          return false;
        }).length;
        return { fromIcon: Math.hypot(a[0] - hook.pt.x, a[1] - hook.pt.y), toPanel: Math.hypot(a[2] - nx, a[3] - ny),
                 width: parseFloat(line.getAttribute('stroke-width')), dash: line.getAttribute('stroke-dasharray'), stroke: line.getAttribute('stroke'), crossing: crossing };
      })()
    JS
    expect(res['fromIcon']).to be_within(3).of(12 * 1.3 + 3)       # at the ring around the icon
    expect(res['toPanel']).to be <= 2                              # on the panel's border
    expect(res['width']).to be >= 2.5
    expect(res['dash']).to be_nil                                  # solid
    expect(res['stroke']).to eq('#ffffff')                         # the panel's border colour (dark setting: white on black)
    expect(res['crossing']).to eq(0)                               # no tag sits on the connector
  end

  it 'computes the connector from the ring to the nearest point of the panel' do
    screen = xs_screen(xs_fields.merge('closest_details' => 'true'))
    c = screen.evaluate('window.skyConnector(100, 100, 20, { x: 200, y: 50, w: 100, h: 100 })')
    expect([c['x1'], c['y1'], c['x2'], c['y2']]).to eq([120, 100, 200, 100])
    diagonal = screen.evaluate('window.skyConnector(0, 0, 10, { x: 30, y: 40, w: 10, h: 10 })')
    expect(diagonal['x2']).to eq(30)
    expect(diagonal['y2']).to eq(40)
    expect(Math.hypot(diagonal['x1'], diagonal['y1'])).to be_within(1e-9).of(10)
  end

  # ---- A busy sky: no criss-crossing leaders, no overlapping icons or tags --------------------------------------
  # tests/fixtures/skywatch-brussels-busy.json is a real moment from the live backend (21 aircraft over Brussels).
  def busy_mocks
    { 'https://trmnl.bettens.dev/skywatch*' => { json: JSON.parse(File.read(File.join(__dir__, 'fixtures', 'skywatch-brussels-busy.json'))) } }
  end

  TANGLE_JS = <<~JS.freeze
    (function () {
      var svg = document.querySelector('[data-chart] svg').getBoundingClientRect();
      var k = svg.width / +document.querySelector('[data-chart] svg').getAttribute('viewBox').split(' ')[2];   // the page may be scaled (the X)
      var box = function (e) { var b = e.getBoundingClientRect(); return { x: (b.left - svg.left) / k, y: (b.top - svg.top) / k, w: b.width / k, h: b.height / k }; };
      var leaders = Array.prototype.map.call(document.querySelectorAll('[data-xs-leader]'), function (l) {
        return { name: l.getAttribute('data-xs-leader'), x1: +l.getAttribute('x1'), y1: +l.getAttribute('y1'), x2: +l.getAttribute('x2'), y2: +l.getAttribute('y2') };
      });
      var icons = Array.prototype.map.call(document.querySelectorAll('[data-xs-plane]'), function (g) {
        var m = g.getAttribute('transform').split('(')[1].split(')')[0].split(',');
        return { name: g.getAttribute('data-xs-plane'), x: +m[0], y: +m[1] };
      });
      var tags = Array.prototype.map.call(document.querySelectorAll('[data-xs-tag]'), function (e) { var b = box(e); b.name = e.getAttribute('data-xs-tag'); return b; });
      var o = function (p, q, r) { return (q.x - p.x) * (r.y - p.y) - (q.y - p.y) * (r.x - p.x); };
      var cross = function (a, b) {
        var p1 = { x: a.x1, y: a.y1 }, p2 = { x: a.x2, y: a.y2 }, p3 = { x: b.x1, y: b.y1 }, p4 = { x: b.x2, y: b.y2 };
        return o(p1, p2, p3) * o(p1, p2, p4) < 0 && o(p3, p4, p1) * o(p3, p4, p2) < 0;
      };
      var through = function (l, r) {
        for (var k = 0; k <= 60; k++) { var x = l.x1 + (l.x2 - l.x1) * k / 60, y = l.y1 + (l.y2 - l.y1) * k / 60; if (x > r.x + 1 && x < r.x + r.w - 1 && y > r.y + 1 && y < r.y + r.h - 1) return true; }
        return false;
      };
      var res = { leaders: leaders.length, tags: tags.length, icons: icons.length, leaderCross: [], leaderIcon: [], leaderTag: [], iconOverlap: [], tagOverlap: [] };
      leaders.forEach(function (l, i) {
        for (var j = i + 1; j < leaders.length; j++) if (cross(l, leaders[j])) res.leaderCross.push(l.name + '/' + leaders[j].name);
        icons.forEach(function (ic) { if (ic.name !== l.name && through(l, { x: ic.x - 15, y: ic.y - 15, w: 30, h: 30 })) res.leaderIcon.push(l.name + '>' + ic.name); });
        tags.forEach(function (t) { if (t.name !== l.name && through(l, t)) res.leaderTag.push(l.name + '>' + t.name); });
      });
      icons.forEach(function (a, i) { for (var j = i + 1; j < icons.length; j++) if (Math.abs(a.x - icons[j].x) < 29 && Math.abs(a.y - icons[j].y) < 29) res.iconOverlap.push(a.name + '/' + icons[j].name); });
      tags.forEach(function (a, i) { for (var j = i + 1; j < tags.length; j++) { var b = tags[j]; if (a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y) res.tagOverlap.push(a.name + '/' + b.name); } });
      return res;
    })()
  JS

  [['og_plus', 'the 800 px layout'], ['v2', 'the X']].each do |device, label|
    %w[distance eastwest].product([false, true]).each do |axis, panel_on|
      it "keeps a busy sky untangled on #{label} (#{axis}, panel #{panel_on ? 'on' : 'off'})" do
        fields = { 'address' => 'Brussels', 'unit' => 'imperial', 'view' => 'xsection', 'xs_axis' => axis, 'closest_details' => panel_on.to_s }
        res = trmnl.render(view: 'full', device:, mocks: busy_mocks, custom_fields: fields).evaluate(TANGLE_JS)
        expect(res['tags']).to be >= 5
        expect(res['leaderCross']).to be_empty
        expect(res['leaderIcon']).to be_empty
        expect(res['leaderTag']).to be_empty
        expect(res['iconOverlap']).to be_empty
        expect(res['tagOverlap']).to be_empty
      end
    end
  end

  [['og_plus', 'distance', false], ['og_plus', 'eastwest', true], ['v2', 'distance', false]].each do |device, axis, light|
    it "draws the busy Brussels sky (#{device}, #{axis}, #{light ? 'light' : 'dark'})" do
      fields = { 'address' => 'Brussels', 'unit' => 'imperial', 'view' => 'xsection', 'xs_axis' => axis, 'closest_details' => 'true' }
      screen = xs_screen(fields, mocks: busy_mocks, light:, device:)
      expect(screen.problems).to be_empty
      expect(screen).to match_snapshot("xsection-busy-#{device}-#{axis}-#{light ? 'light' : 'dark'}")
    end
  end

  # ---- Map colours setting (map_theme) --------------------------------------------------------------------------
  # Dark stays the default (the snapshots above prove it byte for byte). Light: the screen loses its dark classes,
  # so framework text, icons and the map follow, and the plugin draws black on white in the radar and the
  # cross-section. Run in the browser, so the classes are those left after the page script ran.
  let(:light_fields) { custom_fields.merge('map_theme' => 'light') }
  let(:screen_classes) { "document.querySelector('.screen').className" }

  %w[full half_horizontal half_vertical quadrant].each do |layout|
    [['radar', {}], ['xsection', { 'view' => 'xsection', 'xs_axis' => 'distance', 'xs_heading' => '90' }]].each do |view, extra|
      it "map_theme light drops the dark screen classes and draws black on white (#{layout}, #{view})" do
        fields = light_fields.merge(extra)
        screen = trmnl.render(view: layout, device: 'og_plus', mocks:, custom_fields: fields)
        expect(screen.evaluate(screen_classes)).not_to match(/dark-mode/)
        expect(screen.html).to include("var darkMode   = 'no' === 'yes'").or include("var settingDark = 'no' === 'yes'")
        dark = trmnl.render(view: layout, device: 'og_plus', mocks:, custom_fields: fields.merge('map_theme' => 'dark'))
        expect(dark.evaluate(screen_classes)).to match(/dark-mode/)
      end
    end
  end

  it 'tags follow the theme (light and dark cross-section)' do
    cls = "Array.prototype.map.call(document.querySelectorAll('.text-stroke'), function (c) { return c.className; }).join(' ')"
    light = trmnl.render(view: 'full', device: 'og_plus', mocks:, custom_fields: light_fields.merge(xs_fields)).evaluate(cls)
    dark = xs_screen(xs_fields).evaluate(cls)
    expect(light).to include('text--white').and include('text-stroke--black')
    expect(dark).to include('text--black')
    expect(dark).not_to include('text--white')
  end

  it 'draws the light cross-section like the plugin built light (snapshot)' do
    screen = trmnl.render(view: 'full', device: 'og_plus', mocks:, custom_fields: light_fields.merge(xs_fields))
    expect(screen.problems).to be_empty
    expect(screen).to match_snapshot('xsection-distance-maptheme-light')
  end

  # The radar draws no pixels here (no WebGL), so the colour table the page script ships is asserted: light has
  # solid black aircraft (dark grey on the ground or low) with a white outline, never the white dark-mode fills.
  %w[full half_horizontal half_vertical quadrant].each do |layout|
    it "map_theme light ships black aircraft fills and no white ones (#{layout})" do
      light = trmnl.render(view: layout, mocks:, custom_fields: light_fields).html
      body = light[/function altPlaneColor.*?\n      \}/m]
      expect(body).to include("return '#000000'")
      expect(body).not_to match(/#(ffffff|eeeeee|cccccc|aaaaaa)/)
      expect(light).to include("ou.setAttribute('stroke', '#ffffff')")
      expect(radar_page(layout)[/function altPlaneColor.*?\n      \}/m]).to include("return '#ffffff'")
    end
  end

  # ---- Colour screens ------------------------------------------------------------------------------------------
  # TRMNL Frame, OG B/W/R/Y, Inky Impression and others have a palette without greys, so greys dither. There SkyWatch
  # draws in the palette's own colours (src/shared.liquid, template colors); grey screens keep the grey design.
  COLOR_SCREENS = { '6a' => 'seeed_e1002', '7a' => 'inky_impression_7_3', '4bwry' => 'og_bwry', '3bwr' => 'waveshare_7_5_bwr', '3bwy' => 'byod_custom' }.freeze
  HEX = { red: '#ff0000', yellow: '#ffff00', green: '#00ff00', blue: '#0000ff', orange: '#ffa500' }.freeze

  def color_screen(palette, fields, mocks: self.mocks)
    trmnl.render(view: 'full', device: COLOR_SCREENS.fetch(palette), palette: "color-#{palette}", mocks:, custom_fields: fields)
  end

  def rgb(hex) = "rgb(#{hex[1..].scan(/../).map { it.to_i(16) }.join(', ')})"

  # The colour SkyWatch gives an aircraft on a palette: the same rules as skyColors() in the template.
  def expected_fill(palette, dark, alt, emergency)
    return palette == '3bwy' ? HEX[:yellow] : HEX[:red] if emergency
    fg = dark ? '#ffffff' : '#000000'
    ground = alt == 'ground'
    ft = ground ? 0 : alt.to_f
    if %w[6a 7a].include?(palette)
      return HEX[:blue] if ground
      return HEX[:green] if ft < 10_000
      return(dark ? HEX[:yellow] : (palette == '7a' ? HEX[:orange] : fg)) if ft < 25_000
      return fg
    end
    dark && palette.include?('y') && (ground || ft < 10_000) ? HEX[:yellow] : fg
  end

  XS_FILLS_JS = <<~JS
    [].map.call(document.querySelectorAll('[data-xs-plane]'), function (g) {
      var uses = g.querySelectorAll('use'); return [g.getAttribute('data-xs-plane'), uses[uses.length - 1].getAttribute('fill')]; })
  JS
  TAG_COLORS_JS = <<~JS
    [].map.call(document.querySelectorAll('[data-xs-tag], [id^="sky-cards-"] > div'), function (t) {
      return [t.textContent, getComputedStyle(t).backgroundColor, [].map.call(t.children, function (r) { return getComputedStyle(r).color; })]; })
  JS

  %w[6a 7a 4bwry 3bwr 3bwy].each do |palette|
    it "colours each aircraft by altitude in the cross-section (#{palette})" do
      screen = color_screen(palette, xs_fields)
      expect(screen.problems).to be_empty
      alts = fixture['data']['ac'].to_h { [it['flight'].to_s.empty? ? it['r'] : it['flight'], it] }
      fills = screen.evaluate(XS_FILLS_JS)
      expect(fills.size).to be > 5
      fills.each do |name, fill|
        a = alts.fetch(name)
        next if a['alt_baro'] != 'ground' && [10_000, 25_000].any? { (a['alt_baro'].to_f - it).abs < 600 }   # field-elevation margin
        expect(fill.downcase).to eq(expected_fill(palette, true, a['alt_baro'], a['squawk'] == '7700')), "#{name} at #{a['alt_baro']}"
      end
    end
  end

  it 'draws the emergency in red: ring, icon and tag, white text (6a)' do
    screen = color_screen('6a', xs_fields)
    ring = screen.evaluate("document.querySelector('[data-xs-plane=\"DLH4AB\"] circle[stroke-dasharray]').getAttribute('stroke')")
    expect(ring).to eq(HEX[:red])
    mayday = screen.evaluate(TAG_COLORS_JS).find { it[0].include?('MAYDAY') }
    expect(mayday[1]).to eq(rgb(HEX[:red]))
    expect(mayday[2].uniq).to eq([rgb('#ffffff')])
  end

  it 'draws the emergency tag in yellow with black text when the palette has no red (3bwy)' do
    mayday = color_screen('3bwy', xs_fields).evaluate(TAG_COLORS_JS).find { it[0].include?('MAYDAY') }
    expect(mayday[1]).to eq(rgb(HEX[:yellow]))
    expect(mayday[2].uniq).to eq([rgb('#000000')])
  end

  %w[radar xsection].each do |mode|
    it "keeps greys out of tags and the panel on a colour screen (#{mode})" do
      screen = color_screen('6a', cd_fields.merge('view' => mode))
      tags = screen.evaluate(TAG_COLORS_JS).reject { it[1] == 'rgba(0, 0, 0, 0)' }
      expect(tags.size).to be > 3
      tags.each do |text, bg, rows|
        expect([rgb('#000000'), rgb(HEX[:red])]).to include(bg), text
        expect(rows.uniq).to eq([rgb('#ffffff')]), text
      end
      greys = screen.evaluate(<<~JS)
        [].filter.call(document.querySelectorAll('[data-closest-panel] *'), function (e) {
          var c = getComputedStyle(e).color.match(/\\d+/g).map(Number);
          return e.textContent.trim() && e.children.length === 0 && c[0] === c[1] && c[1] === c[2] && c[0] > 0 && c[0] < 255; })
          .map(function (e) { return e.textContent; })
      JS
      expect(greys).to eq([])
    end
  end

  it 'gives the closest aircraft one accent: ring, connector and panel border (radar on a dark map: yellow)' do
    screen = color_screen('6a', cd_fields)
    marker = screen.evaluate("document.querySelector('[data-closest-marker]').getAttribute('stroke')")
    connector = screen.evaluate("document.querySelector('[data-closest-connector]').getAttribute('stroke')")
    border = screen.evaluate("getComputedStyle(document.querySelector('[data-closest-panel]')).borderTopColor")
    expect([marker, connector]).to eq([HEX[:yellow], HEX[:yellow]])
    expect(border).to eq(rgb(HEX[:yellow]))
  end

  it 'uses blue for the accent and black tags on the light map (6a)' do
    screen = color_screen('6a', cd_fields.merge('map_theme' => 'light'))
    expect(screen.evaluate("document.querySelector('[data-closest-marker]').getAttribute('stroke')")).to eq(HEX[:blue])
    expect(screen.evaluate(TAG_COLORS_JS).map { it[1] }.uniq - [rgb(HEX[:red])]).to eq([rgb('#000000')])
  end

  it 'draws the sun in yellow on a colour screen' do
    sun = color_screen('6a', sm_fields, mocks: noon).evaluate("document.querySelector('[data-xs-body=\"sun\"] circle').getAttribute('fill')")
    expect(sun).to eq(HEX[:yellow])
  end

  it 'keeps grey screens grey: no palette colour on an aircraft, tag or panel' do
    %w[radar xsection].each do |mode|
      screen = trmnl.render(view: 'full', device: 'og_plus', mocks:, custom_fields: cd_fields.merge('view' => mode))
      fills = screen.evaluate("[].map.call(document.querySelectorAll('use[stroke=\"none\"], [data-closest-marker], [data-closest-connector]'), function (u) { return u.getAttribute('fill') !== 'none' ? u.getAttribute('fill') : u.getAttribute('stroke'); })")
      expect(fills.compact.map(&:downcase) & HEX.values).to eq([]), mode
      backgrounds = screen.evaluate(TAG_COLORS_JS).map { it[1] }
      expect(backgrounds.map { it.scan(/\d+/).first(3).uniq.size }.uniq).to eq([1]), mode   # r = g = b: grey
    end
  end

  %w[6a 4bwry].each do |palette|
    it "draws the colour cross-section (#{palette})" do
      expect(color_screen(palette, cd_fields.merge('view' => 'xsection'))).to match_snapshot("xsection-color-#{palette}")
    end
  end

  context 'on colour screens' do
    it_behaves_like 'a publishable recipe',
                    screens: [{ device: 'seeed_e1002', palette: 'color-6a' }, { device: 'og_bwry', palette: 'color-4bwry' }],
                    dark_mode_screen: { device: 'seeed_e1002', palette: 'color-6a' }, option_screens: []
  end
end
