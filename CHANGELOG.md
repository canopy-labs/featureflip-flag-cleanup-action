# Changelog

What changes for you in each release. The newest is first.

A release takes its section from this file: the section for the version being
released becomes the body of its GitHub Release, and a release whose version
has no section here is refused before anything is built. Changes that have not
been released yet are kept as separate notes and gathered into the version's
section when it is released.

## 2.35.0

### Added

- TypeScript: a flag read whose key is taken off a context object,
  `ax.features.enabled(ax.features.NewCheckout)`, is resolved to the enum entry
  when the object's declared type says `features` is `typeof Features`, alone or
  with other members (`typeof Features & { enabled(...): boolean }`). The type is
  taken at its word. The enum entry is kept.
- **Python:** an accessor written with the position of its key, `has[0]` included, is now taken at its word. A call with
  another flag's plain string in that position and no `*` or `**` no longer refuses the flag because a keyword beside it
  (`has("other-flag", actor=user)`) has a name that another file may bind to the key. A keyword that the file itself shows to
  be the key still refuses it. A plain `has` works as before, and the refusal now says that `has[0]` is the way out.
- Python: a flag read stored in an attribute (`self._is_enabled = is_enabled(user, "new_checkout")`) no longer refuses the
  flag. The read becomes the literal, the attribute and everything that uses it stay as written, and the pull request says
  the removal is partial and lists every use of the attribute, the tests and helpers that name the flag and so may now
  fail, and the test files that may rely on it. The flag is still refused, with the test named, when a test may expect the removed value of the attribute.

### Changed

- C#: when integration tests call an endpoint that goes with its gate, the refusal names the file and line of every such
  call and says what to do: delete those tests if they only check the removed behaviour, then run again. An address that
  may belong to another endpoint, or that no HTTP call is seen with, is listed separately, to be checked first. A test's
  call by absolute address on this machine (`http://localhost/orders/1/redirect`) refuses too. The endpoint used to be
  deleted without a word about that test.
- C#: a test fixture's line that turns the removed flag on is deleted in more cases. A read of another key's constant is
  recognised when several classes have a member of that name, and a call on a mock the test makes itself, a call handed
  a `Guid` and a `bool` property of the read's name no longer keep the flag. When one does, the refusal names the line.
- **Swift:** a flag that used to be removed can now be refused. This happens when a `switch` in a SwiftUI `body`, or in a
  closure or getter that may be a result builder, has a `case` that holds nothing but the removed branch
  (`case .home: if <read> { Banner() }`, with the flag served off). Such a `case` can neither be left empty nor take a
  `break`. The run then exits with code 1 and names the file: give the `case` another statement, or take the flag out of it by hand, and run
  again. Where the whole `switch` does nothing any more, it is removed.
- JavaScript: the refusal of a flag read whose accessor could be async no longer tells a `.js` file to declare `: boolean`, which is a syntax error there. It now says to return a comparison (`… === true`), and where the read resolves to an export it names the exact `trusted-accessors` entry to write (`src/lib/features#isOn`). An accessor that returns an array, a function or a class is told that this is not a boolean.
- TypeScript: a use of such an entry that is not a flag read (`console.log(ax.features.NewCheckout)`) is now listed in the
  pull request, as `console.log(Flags.NewCheckout)` always was. It used to go unnoticed.
- TypeScript: the entries of an `enum` of flag keys are taken to keep their
  values while the program runs. A script that loads a file by a name only the
  run knows (`require(path)`), and `Object.keys`, `Object.values` or
  `Object.entries` of the enum, no longer keep every read of its entries. A
  write that a file of the repository shows still does. `as const` objects and
  classes are judged as before.
- The pull request no longer says that every place listed for an enum entry or
  class attribute still evaluates the flag. Some only keep the entry, and a
  read can be missing from the list. Before you archive the flag, check each
  place, search for the entry's name and rewrite every read, then delete the entry.
- TypeScript: a use of an `enum` entry that is no flag read
  (`other(Flags.X)`, `case Flags.X:`) no longer keeps the flag reads beside it
  in the same file. They are removed, and the use stays and is listed for a person to
  check. In a test file, or beside a call that names the flag accessor directly
  in a form no rule rewrites, the reads are still kept.
- TypeScript and JavaScript: spreading an `enum` of flag keys into an object
  literal (`{ ...Flags, enabled }`) no longer keeps every read of its entries.
  The spread copies the values and hands nobody the enum. The entry itself is
  still left in place, and the pull request names the spread.
- A run takes less time, most of all in a TypeScript repository where many files import each other. What is removed does
  not change.
- TypeScript and JavaScript: fewer needless refusals. A file that holds the accessor's module in a local no longer keeps
  the flag because another function binds the same name. An import of an npm package called `sqlite`, `sea` or `test` is
  no longer taken for Node's own module, nor `.babelrc.bak` for a Babel config.
- Python: a wrapper is removed when its local has the name of the client's member
  (`client = {...}`, then `sdk.client.variation("k", client, False)`).
- **PHP:** when a constant's text is the flag's key, the files that only name a class
  holding it (`Page::class`) are counted in one row at the constant (`class-named`),
  not listed one by one. Every place that may read the constant by name is
  still listed.
- **All languages:** the pull request's list of tests that may now fail counts
  lines, since one line in a helper or a hook can belong to many tests. Such
  lines come first, so the cut at 20 does not hide them.
- **PHP:** Laravel Pennant's route middleware, `EnsureFeaturesAreActive::using('k')`, is
  removed from its route or group when the flag is served on (with `accessors: active`).
  When the flag is served off, it stays and is listed as a route gate, since the routes
  behind it are yours to delete. The string forms (`'features:k'`, by an alias your code
  maps to the middleware) are listed, on or off.
- **Python:** `accessors` that name one accessor with two positions, `[0]` among them (`has[0], has[1]`), now stop the run
  at start-up with an error. The `[0]` used to be ignored. Keep the position the function takes the key at.
- Python: the own tests of an accessor you list in `trusted-accessors` no longer refuse a flag stored in an attribute.
  Where the removal would stop at a file that tests only the accessor, the file is kept as written and the pull request
  lists it.
- TypeScript/JavaScript: a test that uses the shared GrowthBook client only with other flags' keys no longer keeps the
  flag. The flag is removed, the test is not changed, and the pull request names every such test, since it may now fail if
  it renders code that read the flag. This needs every key the test hands to the client to be shown to be another flag's, and the
  client to be the SDK's own; a mock that answers for every flag still refuses.

### Fixed

- C#: a gated controller or action is no longer kept because an Entity Framework Core model snapshot or migration has a
  navigation of the same name (`.WithMany("Versions")`, `b.Navigation("Versions")`).
- C#: an endpoint behind a removed flag no longer keeps the flag only because other code still reads it, or a comment
  spells its key. The line that turns the flag on in a test is deleted once nothing reads the flag in the finished result.
  Where other code reads the flag too, a line that turns the flag on refuses it and is named, together with any tests
  that call the deleted endpoint.
- C#: a file with Windows line endings keeps them when code behind an attribute gate is deleted from it,
  and each line of a file with mixed endings keeps its own.
- C#: the flag is refused, and that line kept, when a test looks at the calls a mock received (`ReceivedCalls()`) and the
  mock may be the one the flag is turned on for.
- C#: that line is no longer deleted when it is the whole body of an `if`, `else` or loop without braces, which made the
  next statement the body, or when its key is another constant of the same name, such as one a test project declares
  for itself. The flag is refused in both cases.

Check removals already merged in C#: look in the test files of a pull request that deleted a gated endpoint for a deleted line that turned the flag on (`IsEnabled(…).Returns(true)`). If an `if`, `else` or loop without braces stood above it, the next statement is now its body: put the braces back. If the line's key was a constant that the test project declares itself, restore the line.
- C#: a flag whose key constant is logged in the `catch` around its read
  (`_logger.LogWarning(ex, "Evaluating {Flag} failed", FlagKey)`) is no longer refused. The read is replaced by the value
  you keep, and the constant stays with the log line; the pull request lists the file among those that still reference
  the flag.
- C#: a key constant handed to an `ILogger` no longer refuses the flag because another program in the repository, one
  that no project builds together with it, reads flags by a variable key.
- C#: when the branch you keep logs the key constant and also holds a gate attribute with it
  (`app.MapGet("/a", [FeatureGate(FlagKey)] () => …)`), the flag is now refused. The gate used to be left there, still
  asking for a flag whose removal looked finished.
- C#: a refusal no longer names classes whose own constant of the same name (`FlagKey`) holds another flag's key.
- C#, TypeScript and JavaScript: a flag is no longer refused because Ruby code in the same repository calls `const_set` or
  `remove_const`.

Check removals already merged in C#: search for your gate attribute (such as `[FeatureGate(`) with the key or key constant of a removed flag. Take a gate that is left over off its endpoint before you archive the flag.
- C#: a Moq setup for any key could be removed when a base class of the test or its fixture was taken for another class of the same name: one named through a `using` alias or written with a namespace (`Vendor.MockFixture`), a name written with a `\u` escape, or a class head split by `#if` after `class`. Such a base now counts as one the checkout does not declare, so the flag is refused. A base class with an `allows ref struct` constraint no longer refuses the flag.

Check removals already merged in C#: look for a deleted Moq setup for any key (`Setup(… => ….IsEnabled(It.IsAny<string>()))`) in a test whose base class is named through a `using` alias or with its namespace. If other tests relied on it, put it back: without it the mock answers `false` for every flag.
- C#: a flag is no longer refused over a Moq setup that no `VerifyAll()` can fail on after the removal. That is a setup whose key is a parameter of its `[Theory]` when every row is an `[InlineData]` with a string literal and none names the flag, and a setup for any key that stands in another xUnit test than the file's `VerifyAll()` calls, when each test makes its own mock and hands it to no other code.
- C#: when a removal leaves a Moq setup unused that a `VerifyAll()` in another
  file (a helper, a teardown, your own `Mock<…>` class) may check, the pull
  request now names the setup and that line, instead of saying nothing.
- C#: a test file with Windows line endings is now checked for such setups like
  any other.
- Dart: a flag read through a map keyed by an enum entry (`_overrides[Flags.x] ?? true`) is no longer removed when your own code fills the map with the removed value in a less direct way: through a constant, a function, getter or method that only returns it, a field of the entry, `bool.parse('false')`, a comparison of literals or entries, an argument of `put` or `copyWith` that is no literal, an inverted or defaulted copy of a constant map, a loop over a list or records, a `Map<Flags, Object>` that is `.cast()`, or a callback no user starts (`onReady:`). Each place is listed. A bool map in a variable that is never read no longer blocks the flag.

Check removals already merged in Dart: if your accessor looks the flag up in a map with an enum entry as key, search for the places that fill that map. Where one gave the removed entry the value you did not keep, the code ran the deleted branch there: restore it, or remove that write if it was a leftover.
- **PHP:** a page that prints a function of yours that only returns the flag
  (`<?= newCheckout() ?>`) keeps the value, `<?= true ?>`. The call was deleted and
  left `<?=  ?>`, which PHP can't parse.
- **PHP, Dart:** a call of such a function whose result nobody uses is now removed as
  the whole body of an `if`, `else` or loop without braces too (`if ($x) newCheckout();`
  becomes `if ($x) { }`), and in Dart after a label or alone in a `case`, which gets
  `break;`. Such a call was kept, and the function with it.
- **Dart:** two or more such calls that are all a `case` holds are now replaced by a `break;` too.
  They were deleted, and the empty `case` ran the next one's body.

Check removals already merged in PHP: search your templates for the pattern `<\?=\s*(/\*.*?\*/\s*)?\?>`, which finds `<?=  ?>` and `<?= /* b */  ?>`, and put the value the flag was removed for, `true` or `false`, back in it. Look also for two spaces after `<?=`, as in `<?=  a() ?>`: the deleted call stood in front of `a()`, and its value is no longer printed.
- **Dart, Swift:** a `case` the removal leaves without a statement gets `break`. In Dart the empty `case` used to run the
  next one's body. In Swift the whole `case` was deleted, so its value went to `default`. A Swift `switch` left doing
  nothing is removed.

Check removals already merged in Dart: search for a `case` with nothing in it that stands right above another `case` or `default`. If a pull request emptied it, put `break;` in it.

Check removals already merged in Swift: search the diffs of the pull requests for a deleted line that starts with `case`. If its `switch` has a `default`, put the `case` back with `break`, or with `EmptyView()` in a SwiftUI `body`.
- **Kotlin:** a branch the removal keeps no longer takes the `else` of the `if` around it. `if (q) if (<read>) { if (r) a() } else b() else c()`
  became `if (q) if (r) a() else c()`, where `c()` runs in other cases than before. The kept branch now stays in braces.
- **Kotlin:** removing a statement without braces, such as a loop, whose body ends in `++`, `--` or `!!` no longer takes
  the next line with it (`if (<read>) for (i in list) n++`, with the flag served off).

Check removals already merged in Kotlin: search for two `if` on one line with an `else` behind them (`if \(.*\) if \(.*else`), and compare which `if` the `else` belonged to. In the diffs of the pull requests, look for a deleted line ending in `++`, `--` or `!!`: if the line below it was deleted too, put that one back.
- **Swift:** a flag read that is a statement of its own is deleted with its line
  (`flags.isOn("KEY")` alone on a line), unless something may use its value. It used to leave a bare `true` or `false`, which
  `swiftc` warns about.
- TypeScript and JavaScript: a `const` holding the flag was deleted although a direct `eval(…)` in its block read it by name, which then failed with a `ReferenceError`. The declaration now stays with its literal value (`const on = true;`), and its other uses are still replaced. `redis.eval(…)`, `window.eval(…)` and an `eval` elsewhere in the file change nothing. A use of the name inside a `with` statement that starts after the declaration, which may mean a member of the object, is no longer replaced.

Check removals already merged in TypeScript and JavaScript: search for `eval(` and `with (` in the files a pull request changed. If the text that runs there names a deleted `const`, put the declaration back with the kept value.
- TypeScript and JavaScript: a line that both reads and writes an enum of flag
  keys (`Object.assign(Flags, { X: typeof Flags })`) now keeps every read of its
  entries. The write could be missed behind the read.

Check removals already merged in TypeScript and JavaScript: search for `Object.assign(` with your enum of flag keys as its first argument. If the write gives an entry another key, a removed read of that entry was a read of that other flag: restore it.
- TypeScript and JavaScript: a Jest `moduleNameMapper` key with an escape, such as `'\\.svg$'` or `'\\.(css|less)$'`, was read as matching every package a test imports. With `isolated-test-mocks`, tests that cannot reach the flag were then listed for review all the same. The key is now read as the pattern it spells. One that cannot be read or checked safely still counts as matching.
- TypeScript and JavaScript: a constant several tests share that gives the flag the removed value (`const FLAGS_ON = { 'k': true }`, removed as off) was emptied without a word, and a test expecting the removed value stayed behind and failed. Every test that reads it is now judged: one whose own title says the flag is in the removed state is deleted and listed, provided the title speaks of no other flag and either spells the key or the constant sets no other key, and any other refuses the flag and is named. The same holds when the value is nested, spread, assigned in a `beforeEach`, returned by a function of the test file, or imported from a test helper.

Check removals already merged in TypeScript and JavaScript: look in changed test files for a constant that became empty (`= {}`) or lost the flag's key. A test that still uses it runs the kept branch now, whatever its title says: delete it if it was written for the removed one.
- A Python function in a file with stray carriage returns (`\r` without `\n`) is left alone where the lines can no longer
  be told apart. The removal could stop with an error there, or delete the line that sets the flag's variable and leave
  the variable in use.

Check removals already merged in Python: `grep -rlP '\r(?!$)' --include='*.py' .` lists the files with stray carriage returns. If a pull request changed one of them, look for a name that is used but no longer assigned.
- Java: replacing a conditional by its `null` arm could leave code that does not compile (`var x = null;`) or that calls another overload (`one(null)`). Where the place needs the type the conditional had, it is now written: `String x = null;`, or `(String) null`. Where the deleted arm does not show the type, the flag is refused and the line is named. This covers a lambda's result that later calls use, static imports, anonymous classes, generic calls, a conditional or `switch` beside a primitive, a `var` resource, and some JDK calls such as `new RuntimeException(…)` and `Logger.log`. SLF4J calls such as `log.info("x {}", null)` are not judged.

Check removals already merged in Java: search for a bare `null` argument (`(null)`, `, null)`) that a pull request put in the place of a conditional. If the method has overloads, compare which one is called now, and write the type in front: `(String) null`.
- Java: removing a conditional with two number types could change a result: `var n = flag ? k : 2.5` became `var n = k`, an `int`, so `n / 2` differed. The type is now kept (`double n = k;`, `(double) k`) where it matters, and the flag is refused where the other branch's type is not told and the place would show the difference. This also covers a literal in arithmetic passed to a `long` or `double` parameter, `size()` or `length()` of library types that do not count in `int` (and of a class extending one), and overloads inherited from a library class or written with varargs.

Check removals already merged in Java: look for a removed conditional whose two arms had different number types (`flag ? k : 2.5`, `flag ? count : total` with an `int` and a `long`, or `flag ? 'a' : i`). Where the kept arm is now divided, multiplied, printed, stored in a `var` or passed to an overloaded method, put the wider type in front: `(double) k`.
- Kotlin and Dart: removing a conditional could leave `val x = null` (`final x = null`), which has lost its type. Where the same file reads a member on the variable or assigns it, the type is now written if the removed branch shows it (a literal or an `as` cast), and otherwise the pull request names the variable: a Kotlin build may fail there, and a Dart call on it may throw when the program runs.
- Kotlin: the same goes for a variable whose type is needed through another variable, a generic result such as `listOf(x)[0].name`, a `for` loop, a function your checkout overloads (which could silently call another overload) or a read in another file.

Check removals already merged in Kotlin and Dart: search for `(val|var|final) \w+ = null;?$`. If a pull request put the `null` there and the variable is used further on, write the type (`val x: String? = null`, `final String? x = null`).
- TypeScript and JavaScript: a flag is refused when a file hands the accessor's module on beside a default value that
  names it (`const { a = flags } = options; register(flags)`), a type with a parameter of its name
  (`const f: (flags: string[]) => void = cb; register(flags)`) or a `switch` that declares the name. The flag used to be
  removed although that code may replace the accessor.
- C#: an indented file-based-app directive that holds `/*` (`  #:sdk … /*`) no longer hides the code after it from the
  checks on route reads.

Check removals already merged in TypeScript and JavaScript: search for code that hands the whole module of your flag function to another function (`import * as flags from …`, then `register(flags)`). If that function replaces the flag function while the program runs, compare the removed value with what it answered for that flag.

Check removals already merged in C#: only if a file-based app has an indented `#:` line that holds `/*`, look whether the code after that line still reads a route a pull request deleted.
- **PHP:** a `class_alias` whose names are the keys of an array written out in
  the same function, as in an autoloader for renamed classes
  (`if (isset($aliases[$class])) { class_alias($aliases[$class], $class); }`),
  no longer holds back every flag whose class or constant that file mentions.
  Only a flag whose class is one of the keys is.
- **PHP:** when a file may declare a second class or constant of the flag's
  name, the pull request now lists the line that causes it: the computed
  `class_alias` or `define` (`computed-name`), or the first line that cannot be
  parsed (`unparsed-file`). Before, it listed the first line mentioning the name,
  often a `use` of an unrelated class, as `unsupported-form`.
- **PHP, Dart:** a flag read that is a statement of its own (`$flags->isOn('KEY');`)
  is deleted with the statement. It used to leave a bare `true;` or `false;`, which
  Dart's analyzer and PHP's static analysers can report. An `if`, `else` or loop
  without braces keeps `{ }` as its body, and a Dart `case` keeps a `break;`, so
  that it doesn't run the next `case`. A value stays the literal: an argument, a
  `return`, the body of an arrow function, or what `<?= … ?>` prints.
- PHP: while a Laravel Pennant route middleware that asks for the flag stays, a
  test that sets the flag to the removed value is no longer deleted unless the
  run can prove that it asks for no page. The route still answers by the flag.
  The test is kept and listed among the tests that may now fail.
- PHP: where such a middleware is the flag's only use, the test lines that set
  the removed value are now listed too.

Check removals already merged in PHP: if a route still has `EnsureFeaturesAreActive::using(…)` for a removed flag, look for tests that the same pull request deleted, and restore those that ask for a page behind it.
- **PHP:** a loose comparison with the flag that is stored, returned or passed on stays
  true or false. For a flag served on, `$ok = $w == <read>;` became `$ok = $w;`, which
  holds `1`, `'yes'` or an array where your code had `true`. It is `$ok = (bool) $w;`
  now, and the same for `$w != <read>` with the flag served off. In an `if`, a loop or
  a full ternary it is still the bare `$w`, because only the truth of the value counts
  there.

Check removals already merged in PHP: look for a value that was `$x == <flag>` or `$x != <flag>` and is now a bare `$x` outside a condition. If it is compared strictly, encoded as JSON or returned as a `bool`, put `(bool)` in front of it.
- **PHP:** a test that sets a Laravel Pennant flag to the removed value is now
  deleted only when it is written for the removed state. Before, a test that
  would still pass could be deleted when an inner `beforeEach` turned the flag
  back on, when the kept value was set in an array (`Feature::activate(['a', 'b'])`),
  by a helper of your tests (also through other helpers) or a named dataset, after `Feature::purge()`,
  or when the test asserted something before it set the removed value, when `Feature` was a class of your own,
  when the class was no PHPUnit test case, or when your application code still
  read the flag in a form the run does not remove. Those tests now stay, and each
  line that sets the removed value is listed among the tests that may now fail, also
  one in a helper, a trait or a hook of `tests/Pest.php`.
- **PHP:** a test whose mock is said never to be asked (`shouldNotBeCalled()`,
  `shouldNotHaveReceived()`, `Phake::never()`) in a line of its own is no longer
  deleted for what the mock would answer.
- **PHP:** Pest tests with `->with(…)` or `->group(…)` after them are resolved like
  any other. An abstract base test class keeps its line that turns the flag off.
  `Feature::deactivate(['a', 'b'])` and
  `Feature::define('a', function () { return false; })` are listed too.

Check removals already merged in PHP: look for pull requests that deleted tests setting a Pennant flag, and restore a test that turned the flag back on in an inner hook, through a helper or with an array of keys.
- **PHP:** a Laravel Pennant feature class is no longer deleted while a route middleware
  may still ask for its flag: one that names it by string, or a use of the middleware the
  run cannot read (an alias registration, a derived class, a computed key), which is
  listed. Pennant then asked for a feature nothing defined, which could open or close the
  page.

Check removals already merged in PHP: search your routes for `EnsureFeaturesAreActive` and for your alias of it (`'features:`). If a pull request deleted the feature class of a key that stands there, remove the middleware or restore the class.
- **PHP:** a `(bool)` cast and a comparison with `true` or `false` stay where they
  stand in front of a short ternary, which hands out its condition's own value.
  Removing a flag there dropped it, so `(bool) $w ?: <read>` became `$w ?: true`,
  which gives `2` for `$w = 2` where your code gave `true`. The same happened to
  `$w == <read> ?: 3` and `$w == true && <read> ?: 3`, which became `$w ?: 3`, and
  `<read> && $w ?: 3` now becomes `(bool) $w ?: 3`. In an `if`, a loop or a full
  ternary the cast or comparison still goes, because only the truth of the value
  counts there.
- **PHP:** a file is no longer refused as unparsable for a typed constant named
  like a keyword (`const string DEFAULT = 'x'`), a named argument spelled like one
  (`f(list: $a)`, `f(include: $a)`), or PHP 8.5's `(void) f();`. Before, its flag
  reads stayed, and a flag held by a feature class was not removed anywhere when
  such a file might name the class.

Check removals already merged in PHP: look for a short ternary (`?:`) whose condition lost a `(bool)` cast, a comparison or an `&&`/`||` with the flag, and is now a bare value. If more than its truth is used, put `(bool)` or the comparison back.
- **PHP:** a view or file holding an XML declaration (`<?xml version="1.0"?>`, as
  in an RSS feed or a sitemap) no longer keeps a flag held by a feature class or a
  constant in place for spelling the short name of that class. The declaration is
  plain text to PHP.
- **Python:** a test that patches the flag accessor is now decided when the module that reads
  the flag names the key by a constant of its own (`KEY = "new-checkout"`,
  `is_enabled(KEY)`, or `Keys.CHECKOUT`). Until now such a test was left as it was and
  failed after the removal, with nothing reported.
- **Python:** a django-waffle test pin that names the flag through a constant
  (`@override_switch(KEY, active=False)`) is now treated like one that spells the
  key. Until now such a test was left as it was and failed once the branch was
  gone. The constant may be in the file, imported, or on a class; strings joined
  by `+`, plain f-strings and pins imported under another name are read too. When
  a pin may name the flag but the run cannot prove it, and it does not set the
  value the flag keeps, the flag is refused with the line named.
- **Python:** deleting a test of the removed branch no longer leaves another name
  for it behind. `test_b = test_a` raised `NameError` once `test_a` was gone, so the
  whole test file stopped importing. The line now goes with the test and is listed as
  a deleted test. When the test's name is used in any other way (called, passed to a
  decorator, put in a list, imported by another file, called by a subclass), the flag is refused with the
  line named.
- **Python:** a test that patches the flag accessor to the value you remove is now also found
  when it gets to the code another way, and the flag is refused with the test named. Until now
  each of these was left as it was and failed after the removal, with nothing reported:
  - the request is made by a helper, a fixture or a base class, in the test's file or another;
  - the client is imported under another name, returned by a fixture or a helper, or WebTest's
    `TestApp`;
  - the test finds the view at run time (`import_module`, `import_string`, `resolve`);
  - the patch is in `conftest.py`, in a helper, or in a base class of another file;
  - the module gets the accessor by a star import or a fallback `def`, defines it itself, looks
    it up on another module (`features.is_enabled(...)`) or imports it inside the function;
  - the patch target is built (`f"{MODULE}.is_enabled"`), an object handed to
    `patch.multiple`, or the names come from a dictionary (`patch.multiple("app.views", **FAKES)`).
- **Python:** a test is no longer deleted when a helper of another file sets the patched
  accessor's answer again (`views.is_enabled.return_value = True`), or when the test replaces it
  through the module's dictionary (`patch.dict(views.__dict__, {"is_enabled": ...})`). The flag
  is refused. **Check removals already merged** in Python: look for a deleted test that patched the
  accessor and called a helper which sets its answer again, or patched `views.__dict__`. If it checked
  the value you kept, put that part back.
- **Python:** the pull request now lists the tests that set the removed flag through a shared
  helper (`with feature({"new-checkout": False}):`) and don't plainly hand over the value you
  keep, since they may now fail. Until now nothing was said about them. This covers helpers that
  leave every flag a test doesn't name to the real accessor.
- **Python:** a test that patches the accessor with a function for another flag
  (`if name == "banner": return True`, else the real accessor) no longer refuses the flag.
- **Python:** a test that patches the accessor but provably runs nothing that reads the flag is no
  longer deleted; only its patch goes.
- **Python:** a class decorator patching the accessor to the value you keep no longer refuses the
  flag when none of its tests looks at the mock. The same goes for
  `patcher = patch(...)` in a test that only starts and stops it, and for a plain function
  (`patch.multiple(views, is_enabled=lambda *a: True)`) started in `setUp`.
- **Python:** a test that patches the flag accessor in a package's `__init__.py`
  (`@patch("app.views.is_enabled")` with the view in `app/views/__init__.py`) and
  makes a request through a test client now refuses the flag when it pins the
  removed value, as it does for a plain module. So does a patch in `setUp` or on the
  test class, when a test of that class (or of one in the file built on it) makes the
  request, and a patch in a fixture, a helper or another method, when any test of the
  file does. The refusal names that test and its line: the run cannot tell
  whether the page it asks for reads the flag. Until now such a test was left as
  it was and failed, with nothing reported. The same goes for a module whose accessor another
  file imports. In a repository with an `__init__.py` at its root, patches that name
  a module by its path from the root (`app.views.is_enabled`) are now judged too.
- **Python:** a patch that replaces the accessor itself (`new=lambda *a: True`,
  `patch("app.views.is_enabled", lambda *a: True)`, `new=mock.Mock(return_value=True)`,
  `new=fake` or `side_effect=fake` with a one-line function of the file) no longer stops the
  removal when it answers the value you keep. One that answers the removed value still does.
- **Python:** a test that patches the flag accessor and sets its answer again through the
  patched name (`views.is_enabled.return_value = True`, `.side_effect = ...`,
  `.configure_mock(...)`, `views.is_enabled = other`) is no longer deleted; the flag is
  refused and the test named. **Check removals already merged** in Python: look for a deleted
  test that patched the accessor with `return_value=` and then set it again that way. If it
  also checked the value you kept, put that part back.
- **Python:** a flag stored in a private attribute (`self._enabled = <read>`) is now removed
  also when that assignment is all its method does. The reads become the value you keep and
  `pass` takes the assignment's place. Until now the flag was refused.
- **Python:** a test that puts its own function in the place of the one reading the flag, by an
  assignment (`features.has = lambda *a: False`, `client.has = ...`, `setattr(...)`, in the test, a fixture, a helper or
  `setUp`), is no longer left failing without a word. A test whose every assertion only holds with
  the removed value is deleted and listed. One where such an assertion stands beside something else
  refuses the flag, naming the test and the assertion. One that uses code reading the flag, but
  whose result can't be worked out, stays, and the pull request lists it as one that may now fail.
- With a declared accessor, flag map or negated accessor, the checks that run after the flag's reads are replaced saw only your own read names, not the SDK's. A Java test stubbing the removed value for any key could then stay, and the test would run the removed branch without saying so.

Check removals already merged in Java: if your repository sets `accessors` and you merged a Java removal, look for a test that still stubs an SDK read for any key (`when(client.boolVariation(any(), any(), any()))`) with the removed value.
- Ruby: a test or a hook that is all of a one-line method (`def self.shows(t) = it(t) { … }`) is replaced by `nil`. It used
  to be cut out, and what was left, `def self.shows(t) =`, took the `before` block below it as its body, so no test of the
  file ran any more, without an error. The same goes for one right of `&&` or `||`. One whose value is used in another way
  (`x = it("…") { … }`) stays, and the pull request lists it.
- Ruby: the text of a heredoc title (`it(<<~TITLE) { … }`) is deleted with its test. It used to stay behind as code, and
  the file no longer loaded.

Check removals already merged in Ruby: search your specs for a line that ends in `=`, `&&` or `||` where a test stood (`def self.shows(t) =`). Put `nil` behind it, and check that the number of examples RSpec reports for the file is right again.
- **Ruby:** deleting a Minitest test of the removed branch no longer leaves another name for
  it behind. `alias_method :test_b, :test_a` raised `NameError` once `test_a` was gone, so
  none of the file's tests ran. The line now goes with the test and is listed as a deleted
  test. When the test's name is used in any other way (called, called through `send` or
  `super`, made private, used by a mixin or a subclass in another file), the flag is refused
  with the line named.
- **Ruby:** a spec that still passes is no longer deleted when a hook turns the flag to the
  value you remove and the test turns it back through a helper, in a nested group's hook, in a
  shared context of the same file, in a `subject` or in a `let` it defines again, or when the hook has a filter
  (`before(:each, :js)`) and may not run for the test. The same goes for tests defined with
  `it_behaves_like`, `include_examples`, `its`, `focus` or a macro.
- **Ruby:** the pull request now lists every spec left in place that may have run with the
  removed value and so may fail: under a `prepend_before`, `append_before` or `around`, a pin in
  a `let!`, a helper, a method named by `setup :name`, an `if` or a block, and a test whose last line or `ensure` only puts the
  flag back. Until now these were left without a word. More than five tests under one hook are
  one entry with their lines.
- **Ruby:** the tests under a one-line `def setup = Flipper.disable(:k)` are now deleted with it,
  as they were when it takes several lines.

Check removals already merged in Ruby: look for pull requests that deleted specs under a hook with `Flipper.disable` or `Flipper.enable`. Restore a spec that turned the flag back in a nested group, through a helper, a `let` or a `subject`, or whose hook had a filter such as `:js`.
- Ruby: a Minitest test written as `define_method(:test_a) do … end` is decided like `def test_a`: one that covers the removed
  branch is deleted and listed, with a line that only gives it another name, and any other use of its name refuses the flag.
  It used to stay and fail afterwards, and the pull request did not mention it.
- Ruby: where a Minitest class makes several tests with one `define_method("test_#{kind}")` and one may run with the removed
  value, the flag is refused and the line is named. Such a test used to stay and fail. Where a later line sets the kept value
  again, the flag is removed and the pull request lists the line. Where the code does not say that the
  method is a test (`define_method(name)`), it stays and the pull request lists its line. A class's own `test` macro does not count: each call of it is decided. An emptied `define_method(:test_a)` is listed like an emptied `def`.
- TypeScript and JavaScript: titles are read more strictly before a test that
  sets no value for the flag is deleted. Titles such as `other-flag on, my-flag
  ignored`, `unless my-flag is on`, `my-flag is off for guests and on for
  members` or `my-flag disabled button has a tooltip` no longer delete their
  test, and it is named in the pull request instead. Titles are read by lists of
  words, so one can still be misread: look through the list of deleted tests.
- A `describe` deleted on its title goes only when no title inside it speaks of
  another state, also without the key (`when it is on`) or through a table, loop
  or template.
- The pull request lists the tests that went with a deleted `describe` under
  it, and no longer counts the `describe` itself as a test.
- The pull request no longer says that nothing can break in a test file whose
  titles may describe the removed branch.

Check removals already merged in TypeScript and JavaScript: go through the tests listed as deleted in earlier pull requests. Restore one whose title names another flag, holds `unless`, speaks of both states, or only has a word such as `disabled` beside the key, if it covered the behaviour you kept.

## 2.34.0

### Fixed

- Java, Kotlin, C#, Swift, Python, Ruby, PHP and Dart: a removed read took its other arguments with it, including ones that did something. An assignment, `++`, `--`, `await`, `yield` or C# `out` in an argument (`client.isEnabled("key", i++)`) now refuses the flag and names the line. A call or `new` in an argument still goes with the read, and the pull request now names each one with its file and line, unless it is listed in `side-effect-free-calls`. A Swift `&value` handed to the read is named too. A read whose own value is dropped, handed a call listed in `side-effect-free-calls`, now folds. A condition that the rewrite only rewrote no longer counts as removed when deciding which arm never ran.

  Check removals already merged: look for a deleted flag read with an argument beside the key that called, assigned or awaited something. If that did more than build the evaluation context, put it back as a statement of its own.
- Java, Kotlin, C#, Go, Swift, Python, Ruby, PHP and Dart: a flag read that is handed a function (a lambda, a closure, a
  trailing lambda or block, a method reference, a callback object) is no longer folded, which removed the call and with
  it everything the function did. The flag is refused and the line named. A Kotlin read with a trailing lambda was
  rewritten to code that does not compile. A read whose value is plainly left behind is also refused when it is handed an argument
  that cannot be shown not to be a function. **Check removals already merged** for reads of the removed flag that took a
  function.
- TypeScript and JavaScript: a removed read took its other arguments with it, including ones that did something. An assignment, `++`, `--`, `await`, `yield` or `delete` in an argument (`flags.isEnabled("key", i++)`) now refuses the flag and names the line. A call or `new` in an argument still goes with the read, and the pull request now names each one with its file and line, unless it is listed in `side-effect-free-calls`. A read whose own value is dropped still refuses when handed a call's result, which may be a callback, unless the call is named as one that builds the context (`getUser()`) or is listed there.

  Check removals already merged in TypeScript and JavaScript: look for a deleted flag read with an argument beside the key that called, assigned or awaited something. If that did more than build the evaluation context, put it back as a statement of its own.
- TypeScript and JavaScript: an empty method in a class whose header names a type (`implements Client`, `extends Base<Client>`, `@implements`) counts again as a declaration that could be async, since that type may give the method a Promise. Such a flag is refused unless something else shows that the read is synchronous.
- TypeScript and JavaScript: a read handed a callback (`flags.isEnabled("key", (on) => show(on))`, `new Promise((resolve) => flags.isEnabled("key", resolve))`, a callback in an options object) was folded like any other, so the callback never ran again and the promise never settled. The flag is now refused, naming the line. A function that is never given the answer, such as `unleash-client`'s fallback or a default like `() => false`, still folds, and so does a context that merely has methods. Where nothing used the read's own value, a value taken for the evaluation context by its name (`user`, `ctx`) folds and is listed in the pull request.

  Check removals already merged in TypeScript and JavaScript: look for a deleted flag read that passed a function, or an object holding one, beside the flag's key. If the function did something with the flag's value, put the call of the branch you kept back.
- **PHP:** a flag key held in a constant that a trait declares
  (`trait HasKeys { public const DELETION = 'account-deletion'; }`) is now
  followed through the classes using the trait. Reads through `Keys::DELETION`,
  and `self::`, `static::` or `parent::` in those classes, are removed with the
  constant. Before, the constant was deleted while those reads stayed, and PHP
  stopped with "Undefined constant". Nothing in the pull request said so.
- **PHP:** a run that would delete a constant the rewritten code still reads, for
  any reason, now refuses the flag and names the line. That includes a view
  reading `self::NAME` when the class or trait declaring it includes files.
- **PHP:** resolving key constants takes much less time in a large checkout.

Check removals already merged in PHP: look for a pull request that deleted a constant from a trait. If a class using that trait, or code naming such a class, still reads the constant (`Keys::DELETION`, `self::DELETION`), put the constant back or remove the read. Code that runs that line stops with "Undefined constant".
- **Python: a kept-value test is no longer deleted because its file mentions an
  imported name in a pattern or writes an attribute.** `case TestCase():`,
  `for home.x in …` and `home.x = 1` at module level counted as rebinding
  `TestCase` or `home`, so the class around the test could not be read.
- **Python: a base class that the module may rebind is no longer taken for the
  one it imports.** An assignment inside an `if`, `try`, `with`, loop or `match`,
  a `global` in a function, a walrus in a default or a base list, and a write of
  the name through `globals()` or `sys.modules[__name__]` count too.
- **The pull request describes deleted Python tests more exactly.** Tests bound
  by assignment (`test_b = _check`) are listed. A test that set the kept value,
  deleted from a class that stays, has a list of its own. A test that another
  definition of the same body still runs is no longer said to be deleted, and one
  whose other definition may not run is marked. A list cut for
  length says which inherited tests and base classes are missing.

Check removals already merged in Python: look for a pull request that deleted a test class or method in a module that assigns the name of its base class somewhere else, for example inside an `if`, a `try` or a function with `global`. If that test covered the branch you kept, put it back.

## 2.33.0

### Changed

- **The pull request names every test deleted for a mock of the removed value.**
  The list stopped at 20. A Python test class deleted whole has a
  list of its own: the class, its file, each of its tests once, which of them set
  the kept value, and the tests it inherited. A list too long for a pull request
  says how many tests are missing, and a description longer than GitHub accepts
  is cut with a note rather than refused.

### Fixed

- C#: a test class deriving from a generic base with a `where` constraint, or from a base that is
  given constructor arguments, is no longer read as deriving from an unknown class, so an any-key Moq
  setup no longer refuses the flag there. The base lists of a `partial` test class's other parts are
  read too, and a class head split across `#if` branches that cannot be read refuses the flag instead
  of being folded past.

Check removals already merged in C# where a Moq test class splits its class line across `#if`
branches, or lists its base class on another part of a `partial` class: an any-key setup there may
still answer the removed read, or a `VerifyAll` may now fail.
- C#: folding a `ref` conditional (`ref int r = ref (flag ? ref a : ref b);`) keeps the surviving
  operand on its own (`ref int r = ref a;`) instead of leaving a doubled or stray `ref` that does not
  compile. A comment inside the folded conditional goes with it.

Check removals already merged in C#: look for a `ref` that lost its conditional and was left
beside another one (`ref (ref a)`, `ref ref a`) or before a plain value (`int v = ref a;`,
`(ref a)++`, `Read(ref a)`). None of these compile. Delete the extra `ref`.
- TypeScript and JavaScript: a function with an empty body, such as the no-op `isEnabled: function (key) {}` of a test mock that a spy replaces, no longer counts as a declaration that could be async, so it no longer refuses every flag read through that name. A body with any statement in it, or one with a declared type, a cast, a JSDoc type or a decorator, still counts.
- **PHP:** a file holding a nowdoc whose closing word is followed by a
  concatenation (`PROMPT.$this->extra();`, `PROMPT . 'y'`) is no longer refused
  as unparsable. Before, its flag reads stayed, and a flag held by a feature
  class was not removed anywhere when such a file might name the class.
- **PHP:** a file using PHP 8.5's `clone($x, ['a' => 1])` is no longer refused.
- **PHP:** a test that switches a Laravel Pennant class-based feature with
  `Feature::deactivate(Voucher::class)` is now handled like one that names the
  key as a string. Before, the reads were folded and the test stayed, so it
  failed. A test of the removed branch is deleted and listed, a line setting
  the kept value goes, and the feature class goes with them when nothing else
  names it. The same holds for a key held in a constant or an enum case of
  another file.
- **PHP:** `Feature::define('key', true)` in a test, setting the kept value, is
  removed like `Feature::activate('key')`.
- **PHP:** a line in a kept test that still sets a Pennant feature to the removed
  value (`Feature::define('key', false)`, `Feature::for($user)->deactivate('key')`)
  is now listed in the pull request, with its file and line, among the tests that
  may now fail.
- **PHP:** a test line that sets a Pennant feature to the kept value now stays
  while anything outside such test lines still names the flag, for a key spelled
  as a string too: a read that was not folded, a view. Before, the
  line went and the test ran with the feature's default.
- **PHP:** a test that turns the flag on for one user with
  `Feature::for($user)->activate(...)` is no longer deleted because the flag is
  switched off for everyone else in it or in its `setUp`/`beforeEach`.
- **PHP:** a feature class whose qualified name stands in a single-quoted string
  with escaped backslashes (`'App\\Features\\Voucher'`) is kept.

Check removals already merged in PHP projects that use Laravel Pennant: run the tests that switched
the removed feature by its class or by a constant, because they may have stayed and now fail. Look
for a deleted test that turned the flag on for one user only
(`Feature::for($user)->activate(...)`), and for a deleted feature class that a string still names.
- **PHP:** a flag whose tests stub it by calling the real method on a mock no
  longer fails with "syntactically incorrect source code". This covers Prophecy
  and PhpSpec (`$flags->isOn('key')->willReturn(true)`), Phake
  (`Phake::when($flags)->isOn('key')->thenReturn(true)`) and Mockery's
  `allows()` and `expects()`. A test stubbing the removed value is deleted and
  listed, a stub of the kept value or a verification of the read is removed. A
  stub whose value cannot be read refuses the flag and names the line.
- **PHP:** a mock expectation of a call your code only made on the way to the
  flag's read (`$flags->setUser($user)->shouldBeCalled()`) is listed in the pull
  request among the tests that may now fail. So is a test that lost a mock's line
  while something else still names the flag, or whose mock expected the read
  without answering it.
- **Python: a test class pinned to the removed value is no longer kept because
  an unrelated test has the same name as one of its tests.** With
  `@override_switch("k", active=False)` on a class, a `def test_enforce_2fa` in
  any other class used to count as a use of the class's own `test_enforce_2fa`,
  and the flag was refused. It counts now only when that other class may inherit
  from the pinned one. A call, an import, a string, a comment or a CI file naming
  the test still keeps a class with a test that pins the kept value.
- **Python: a wrapper that calls django-waffle or PostHog through its import no
  longer stops a removal.** `def switch_is_active(name): return
  waffle.switch_is_active(name)` used to refuse every flag, as did the same
  helper written with `from waffle import switch_is_active as …` or
  `posthog.feature_enabled(flag, user_id)`. The call now counts as the read it
  is, when the name provably comes from that package.
- **Python: a helper registered for templates no longer stops a removal.**
  django-jinja's `@library.global_function` and Django's `@register.simple_tag`
  (and both libraries' `filter`) hand the function back unchanged, so they no
  longer count as a decorator that may change the key.
- **Python: a test that patches `waffle.flag_is_active` no longer stops the
  removal of a flag read only by `waffle.switch_is_active`.** A patch counts
  only against reads that can run what it replaces.
- **Python: `trusted-accessors` sees two more ways a name is rebound.** After
  `import flags`, a call on `flags` was read as that import even when `from
  .compat import flags` or `with load() as flags:` bound the name again where the
  call sees it. It is now left unresolved. A relative import of the same module
  is no second binding.
- **Python: every accessor a `mock.patch.multiple` replaces is judged.** Only the
  first one was, so a test pinning a second accessor to the removed value could
  be left failing.

Check removals already merged in Python where a test used `mock.patch.multiple` on several accessors
(it may still pin the removed value and fail), or where `trusted-accessors` named a module whose
name the file binds a second time.

## 2.32.0

### Added

- **A key constant read through its own type is folded in the file that declares
  it.** `Self.checkoutKey` in Swift, `Keys.CHECKOUT` or `this.CHECKOUT` in Java
  and Kotlin, `Keys.checkout` in Dart, and `Keys::CHECKOUT` in Ruby and PHP.
  Until now only the bare name was, or a read from another file, and such a file
  came back unchanged, often with no reason given. The constant is removed when
  nothing else uses it; a Swift instance constant (`let key`), and a Swift one
  whose name another file still spells, is kept. A read whose owner could mean something else stays, and
  the log names its line and why.
- **Python: a key constant in parentheses is resolved**, the way `ruff` and
  `black` lay out a long line (`CHECKOUT = (` / `"old-checkout"` / `)`), in its
  own file and from another.

### Changed

- **A typed test loader is read as the call it is.** `jest.requireActual<typeof import("react")>("react")` inside a mock used to count as a loader that could load any file, and kept every key held in an enum or a constant. It now counts only when it can load the key's file.
- **A key held in `new Feature("key", false)` folds in a package that may be published.** Its reads now fold and its declaration stays, listed, as it already worked for a plain string constant.
- TypeScript and JavaScript: a run now also refuses a flag when two statements would run together in the middle of a rewritten passage, and when a statement would become the body of the `if`, loop or label above it. The second has a message of its own.

Check removals already merged in TypeScript and JavaScript: look for an `if`, `else`, loop or label without braces whose body a pull request removed. If the statement below it became its body, put an empty block or the right statement back.

ESLint's `no-empty` can report the new `{ }`. It is safe to remove the whole `if` when its condition does no work.

### Fixed

- C#: the type of a call into .NET is read where it's always the same: the members of `string`, the common number types, `DateTime`, `DateTimeOffset`, `DateOnly`, `TimeOnly`, `TimeSpan`, `Guid`, `Path` and `Task`, `Math.Min`/`Math.Max`, and LINQ's `Count`, `Max`, `Min` and `Sum`. `var x = <read> ? decimal.Parse(s) : 0` silently became `var x = 0`, an `int`; it now becomes `var x = 0m`. Where the kept branch is `default` or `null` beside such a call, the flag is removed instead of refused.
- C#: a value given to `Add`, `Insert` or `TryAdd` of a `List<T>`, a `HashSet<T>` or a `Dictionary<K, V>` gets the type of that parameter, so a kept `null` or `default` there is no reason to refuse the flag any more.

Check removals already merged in C#: look for a conditional on a removed flag that had
a number on the kept side and a call such as `decimal.Parse(s)`, `short.Parse(s)`
or `items.Sum(…)` on the other, and whose value went into a `var`, a calculation,
or an argument of a method with several overloads.
- C#: a kept branch of a conditional on the flag keeps the conditional's type in more places. In `foreach (var n in numbers) { var x = <read> ? 2.5 : n; … }` the type of `n` wasn't read, so `x` silently became an `int`; it now becomes `var x = (double)n`. The same goes for a lambda's parameter, `t.Item1`, `v.Value`, `xs[i]`, `a ?? b`, a sum, a variable declared in both parts of an `#if`, and a `List<T>` or an exception beside a wider type. Types from other calls into .NET or a package still can't be read; the README says what happens then.
- C#: `h?.Part.Size` is read as the nullable value it is, and the type parameter of a generic base class is no longer taken for a type of the class that derives from it.
- C#: a kept product of two names (`<read> ? price : count * size`) gets the conditional's type too.

Check removals already merged in C#: look for a conditional on a removed flag whose
branches had different number types, or one of them nullable, where the kept
branch was a loop variable, a lambda's parameter, part of a tuple, an element of
a list or a calculation, and whose value went into a `var`, a calculation, or an
argument of a method with several overloads.
- Java: a flag used directly as the result of an arrow case now folds. Before,
  the run refused the flag, or wrote code that does not compile:

  ```java
  return switch (k) {
    case 1, 2 -> client.boolVariation("new-checkout", ctx, false);
    default -> legacy;
  };
  ```

  became `case 1, 2 -> default -> legacy;`. It now becomes `case 1, 2 -> true;`.
  In a `switch` statement, where the read's value is not used, the flag is now
  always refused. An assertion that the removal made always true stays when it
  is the whole body of an arrow case.

  To check removals you have already merged: nothing to do if your Java code
  has compiled since. The wrong result never compiles.
- Java: a file in which an arrow case lost its body is now refused, whatever
  removed it.
- **Java: only the flag's own variable is replaced by its value.** With a method, a member or a label of the same name nearby (`boolean active = <read>;` and `user.active()`), the flag was refused.
- **Java: a removed variable no longer leaves a use behind.** When another block of the method declared the same name, the flag's declaration went but `use(active)` stayed, and the build failed. The same happened to a private field read in another field's initializer.
- **Java: a field that a class inherits is no longer taken for the flag's variable.** With `boolean active = <read>;` around `new Listener() { void run() { use(active); } }`, where `Listener` in the same file has a field `active`, the field's read got the flag's value. It compiled.
- Java: `active ^= <read>` keeps the variable when the flag is served as **true**. The write was deleted, although it changes the value.
- Java: a variable keeps its declaration, now with the constant, where the value cannot stand in for it, as in `active.hashCode()` on a `Boolean`.
- Java: a null check of a `Boolean` that holds the flag folds with it: `if (active != null && active)`. Served **true**, it refused the flag.

Check removals already merged in Java: the build fails where a name lost its declaration. Where a field has the same name as the removed variable, the code still builds but reads the field instead. Look also for a constant inside a class body whose superclass or interface has a field of the variable's name.
- Kotlin: removing a flag could change which statement belongs to a branch or a loop, without a warning. With a comment before a branch (`when { on() -> /* c */ load() }`), with a loop whose body stands on the next line, and where a branch lost its only statement, a live statement was deleted, left the loop, or ran only under the condition above it. A branch or a loop body now still holds exactly one statement after the removal; an emptied one becomes `{ }`. Some layouts without braces that the removal cannot place safely are refused.
- Go, Kotlin, Python, Ruby and Swift: a deleted comment no longer takes the `;` before it along.

Check removals already merged in Kotlin: look at a loop or an `if` without braces and
at `when` branches with a comment beside the removed flag.
- Python and Ruby: the local holding the flag stays (`show_new = True`), and so
  do the locals assigned from it, when the
  function hands out its locals by name: `locals()`, `vars()`, `dir()`, `eval`,
  `exec` or the frame in Python, `binding`, `local_variables`, `eval` or
  `instance_eval` with a string in Ruby. It was deleted, so a template rendered with `locals()`
  or `binding` lost the variable. Conditions on the local still fold.
- Ruby: where that local cannot be kept (`show_new = <flag> && begin; go; end and log`),
  the file is left alone and reported.
- Ruby, Python, Go and Swift: a line that starts with `[` after `show_new = true`
  is no longer taken for an index of it, which refused the removal.
- Python: `f"{show_new=}"` keeps the local and its name. It became
  `f"{True=}"`, which prints `True=True`.

Check removals already merged in Python and Ruby: look for `locals()` or `binding` in a function
whose flag was held in a local.
- Python: a constant holding bytes (`CHECKOUT = b"old-checkout"`) is no longer
  taken for the flag's key, which bytes never equal.
- PHP: `Other::FLAG` and `parent::FLAG`, naming another class's constant, are no
  longer folded as this file's constant `FLAG`, nor is `static::FLAG` when a
  class that extends this one declares `FLAG` again. The constant they read could hold
  another key, so a removal could keep the wrong branch. To check removals you
  have already merged, look in their diffs for a removed read of this form:

  ```sh
  git show <commit> -- '*.php' | grep -nE '^-.*\b(parent|static|[A-Z]\w*)::[A-Z_]+\b'
  ```
- PHP: a key constant the same file also looks up by a string
  (`constant('Flags::CHECKOUT')`, `defined('self::CHECKOUT')`) keeps its
  declaration. It was deleted, and the lookup then threw.
- Python: `a() if <read> else b()` with a comment or a line-ending `\` inside it folds to the right branch. A comment after `else` used to become the result, `x = (# new)`, which is an empty tuple. With a comment or a `\` before `if` the expression was left as `a() if True else b()`. A comment inside the expression goes with it.

Check removals already merged in Python: look for parentheses that hold only a comment.
- **Ruby: a kept branch no longer loses statements after a `;`.** When a flag was removed and the `else` branch stayed, everything after the first `;` in that branch was dropped, later lines included.
- Java and C#: a removal no longer stops at random when a quoted string stands next to the flag (`enabled = <read> || matches("beta");`). The same commit could pass in one run and fail in the next.

Check removals already merged in Ruby: look at the branch a pull request kept. If the original had two statements on one line, separated by `;`, compare it with the original and put back what is missing.
- Java and Dart: whether a leftover variable or field went no longer changes from run to run. In about one of seven generated files with redundant assignments, one run removed it and the next kept it.
- **Java and Dart: a declaration with several names keeps the other ones.** `boolean v = <read>, w = ready;` was deleted whole, and `w` with it. Now only the flag's name goes, with its comma and its own comments: `boolean w = ready;`.
- Dart: `<read> && /* why */ ready` keeps `ready`. The comment used to be kept in its place.
- Java and Dart: `for (var v = <read>; ready; )` keeps its first part. It was removed together with its `;`, so the Dart file no longer parsed and the Java flag was refused.
- Dart: a flag assigned to a local of a top-level function, an extension without a name or an extension type no longer stops the run for that file.

Check removals already merged in Java and Dart: the build fails where a name lost its declaration. In Dart, look also for a condition or an argument that became only a comment.
- A removal no longer strips spaces that belong to your program's text. After
  folding a flag, the run tidies the spaces it left at the end of lines; on a
  line it had rewritten or re-indented, that tidy could also cut spaces inside
  a string and so change its value:
  - Dart: a multi-line string (`'''` or `"""`, raw or not), and two trailing
    spaces in a `///` comment (a Markdown line break);
  - Swift: a raw multi-line string (`#"""`), after a `\#(...)` interpolation;
  - PHP: the text after a `?>` closing tag, which the page prints.

  Line ends inside strings, heredocs, template text and comments are now left
  as they were. A file the run cannot parse completely is not tidied at all, so
  a removal there may leave a trailing space for your formatter.

  To check removals you have already merged, list the lines that ended in a
  space or tab before the removal:

  ```sh
  git diff <commit>^ <commit> -- '*.dart' '*.swift' '*.php' | grep -nE '^-.*[[:blank:]]+.?$'
  ```

  For each hit inside one of the places above, compare it with the line that
  replaced it and put the spaces back if they are gone.
- TypeScript and JavaScript: a right removal in code without braces is no longer refused because two of its lines read alike. The check for a statement that slipped under the `if`, loop or label above it compared lines, and could pair the wrong two. Before it refuses, the run now works out what the file should look like with the flag's value filled in, and keeps the rewrite if it is exactly that.
- JavaScript and TypeScript: code after a `return` that the removal leaves unreachable is deleted, and a `var` in the head of a loop or in a nested block there went with it, although it belongs to the whole function. In `k = 1; return a(); for (var k in items) { … }` the assignment then wrote a variable outside the function. The name now stays declared (`var k;`) where the function uses it.
- JavaScript and TypeScript: a member that a flag's condition hands to a call is called without its object, and that got lost behind a cast or a second pair of parentheses: `((<read> ? api.load : old) as any)()` became `((api.load) as any)()`, which calls `load` on `api`. It now becomes `((void 0, api.load) as any)()`. The same goes for `delete` and `eval`.

Check removals already merged in JavaScript and TypeScript: look for a function that assigns a variable it no longer
declares, and for a call of a member in two pairs of parentheses or behind a cast.
- **TypeScript and JavaScript: a removal keeps `new` and its constructor together where a line break stands between them.** With `throw new` at the end of a line and `Error("no")` on the next, removing the flag around it could delete one half and leave the other: `throw new` without its error, or `Error("no");` as a statement of its own. Such code now folds as a whole and keeps its line break. Where the two can't be read together, for example in a generated file or in `new` / `new` / `A(1)`, the run refuses a flag whose removal would change that file.

Check removals already merged in JavaScript and TypeScript: look near a removed flag for a line that ends with `new`. If the constructor that stood on the next line is missing, put it back. Look for a call whose `new` is gone, too. The file often no longer compiles, but it can: `return new` followed by `use(4)` runs as `return new use(4)`.
- TypeScript and JavaScript: a large bundle committed to the repository no longer makes a run use gigabytes of memory. For every computed key (`o[k]`) the run scanned the whole file again and kept each result. A 580 KB bundle needed more than 16 GB, which could end the run; it now takes about 200 MB. The removals are the same.
- **TypeScript and JavaScript: the body of an `if`, `else`, loop or label without braces no longer disappears from under it.** When the whole body was a statement the flag removes (`if (ready) if (<read>) start();`), the next statement became the body and ran only when `ready` was true. An empty block now stays in its place: `if (ready) { }`. The same holds for a test assertion that the flag's value made trivially true (`if (ready) expect(<read>).toBe(true);`).
- TypeScript and JavaScript: `<read> && start()` without a semicolon is now removed when the flag is served as off. It used to leave a bare `false`, and the run refused the flag. A `;` stays on a line of its own only where the statements around it would otherwise run together.
- TypeScript and JavaScript: a flag is no longer refused with "two statements would run together without a semicolon" only because the body of an `if`, a loop or an `else` stands on its own line.
- **TypeScript and JavaScript: a key stays when a script takes a whole module the run cannot place.** `import * as all from "@app/flags"`, where only the bundler knows `@app`, may be the file that declares the flag's enum, constant or key object, and code holding the whole module can change the key. The run saw this for some spellings of the name only. It now treats every name as possibly that file unless it is a Node built-in, a declared or locked package, or a place your `tsconfig.json`, `package.json` or runner config names. The pull request lists the line as `unknown-module` and says which entry to add so the key can be removed.
- **TypeScript and JavaScript: `imports` entries of `package.json`, `paths` of every `tsconfig*.json` in the checkout, and folder dependencies (`file:`, `link:`, `portal:`) now tell this check where a name leads.** An alias that leads elsewhere no longer keeps a flag's key.
- **TypeScript and JavaScript: a key stays when a namespace call hands its module to a function that uses `this`.** `ns.setup()` passes the module `ns` to `setup` as `this`, so `setup` can change the enum or key object the namespace holds. A call of a function that does not use `this` still lets the key be removed.

## 2.31.0

### Added

- Ruby and Swift: four more kinds of test assertion that a removal can turn into one that only fails are recognised, where the run used to leave the failing test without saying so: an RSpec expectation with a failure message, an RSpec `is_expected`, `should` or `expect(name)` whose `subject` or `let` is the flag's read, Swift Testing's `try #require(…)`, and a `withKnownIssue` whose failing expectation was the flag's. When the file itself shows that the test now always fails, the test is deleted and listed. Otherwise it is left as it is and the pull request lists it, with its line, as one to run before merging. None of these refuses a flag.
- Dart: a test's Riverpod override that gives the removed flag the value you keep (`isFeatureEnabledProvider(FeatureFlag.x).overrideWithValue(true)`) is now dropped, once nothing reads the flag through that provider. The pull request names each one dropped. The list must go straight to a `ProviderScope` or `ProviderContainer`, or through a function of the same test file that only passes it on. A test file loses all its overrides of the flag or none. Every other override, one of the removed value included, stays and is listed in the pull request, as before.
- Dart: a flag removed as off is now folded when its accessor also has a second check (`isAvailable(flag) && _state.isEnabled(flag)`), if that check is a `switch` on the flag in the same class that answers a plain `final bool` field of a plain `final` field for it (`FeatureFlag.songs => _config.songs`). The README lists the exact shape. Any other second check, and any such flag removed as on, is still left alone.
- Dart: a doc comment linking to an enum entry (`/// ... [FeatureFlag.newCheckout]`) no longer keeps the file's flag reads from being folded. The entry stays declared, so the link still resolves; the comment is left as it is and listed in the pull request with its line, and the import it needs is kept.
- Ruby: the pull request names the `before` pins of the removed value in groups it did not clean up, with the tests under them, and, when `true` is the kept value, warns that specs relying on Flipper's unset `false` may fail and lists the tests titled as running with the flag off. These are reported, not changed.
- Ruby and ERB: the pull request lists conditions that are now constant but were left in place because the other side calls a method.
- TypeScript and JavaScript: `trusted-accessors` now takes accessors of these
  languages, named by the module that exports them: `src/lib/features#isOn`,
  `src/lib/client#FlagClient.isOn`, `src/hooks#useFlags().isOn`. A read that
  resolves to one is no longer refused because another declaration of the name
  in your repository is async, or because something may replace the accessor.
  The accessor has to be one synchronous function that can be followed to its
  declaration. A read used as a Promise and every other check are unchanged.
- An entry of `trusted-accessors` that trusts nothing (no such function, a
  spelling for a language the run does not read, no read that resolves to it)
  is named in the run's log and in the pull request.
- TypeScript and JavaScript: `trusted-accessors` can name a member of what a
  class's private field holds, `src/mailer#Mailer.#flags.isOn`, for a class that
  is handed its flag client. It covers `this.#flags.isOn(...)` inside that class,
  and is not used when anything but the constructor writes the field.

### Changed

- Java, Kotlin and C#: a redundant assignment to a field that is not private now
  stays, since code in another file may write the field. One to a private field
  that starts with the same value and that nothing else changes is still removed.
- Removing a Python flag whose read is bound to a local variable analyses large files faster. The result is the same.
- Dart: the pull request names each test that overrides the flag's Riverpod provider, with the value it sets. The tests are left as they are.
- Ruby and ERB: `run.nil? && false` and `@run.present? || true` now fold, and the
  dead branch goes with them. This covers `nil?` and `present?`, without
  arguments, on a local or an instance variable. Beside any other call
  (`items.any?`, `file&.attached?`, `run.user`) the condition still stays as
  written so the call runs, and the pull request lists it.
- TypeScript and JavaScript: a test asserting that something was called with
  the flag's key (`expect(knex).toHaveBeenCalledWith("orders")`) no longer
  keeps the flag refused when the key is only the same word: every call that
  can reach the mock is found, and the one asserted is a literal call the
  removal leaves in place. Anything it cannot follow still refuses, and the
  pull request names each assertion kept, to be run.

### Fixed

- Java, Kotlin and C#: an assignment from the flag's read to a field, a property
  or a parameter (`h = client.boolVariation("my-flag", ctx, false)`) is no longer
  deleted when it still matters. The run took it for redundant although the
  variable could hold the other value: a field with no initial value, one that is
  also written as `this.h` or from another file, an inherited field or one of an
  outer class, a field of another object (`o.h = …`), an array element, a
  constructor property, a method or lambda parameter. The code still compiled, but
  kept the wrong branch.
- Java, Kotlin and C#: a redundant assignment that is the whole unbraced body of an
  `if`, an `else` or a loop (`if (q) h = <read>;`) no longer disappears from under
  it, which made the next statement the body. Not covered yet: in Kotlin, a `for`
  or `while` without braces whose body stands on the next line. There the
  assignment still disappears, and the next statement becomes the body.
- Java and Kotlin: the same for a write that repeats the value of a variable declared
  with the flag's read (`boolean v = <read>; if (q) v = false;`).

Check removals already merged in Java, Kotlin and C#: look for an assignment from
a flag read to a field, property or parameter that disappeared in the pull
request. If that variable could hold another value, put the assignment back with
the value the flag served. Look too for an unbraced `if`, `else` or loop whose body
was such an assignment: the statement after it must not have become its body.
In Kotlin, keep checking new removals for a `for` or `while` without braces whose
body, on the next line, was such an assignment.
- C#: a conditional on the flag whose two branches have different types keeps its own type when the kept branch has another one. `var x = <read> ? 2.5 : 1` used to become `var x = 1`, an `int`, so a later `x / 2` gave `0` instead of `0.5`; it now becomes `var x = 1.0`. The same goes for a nullable number beside a plain one, a class beside its base class or interface, and an argument that another overload would have taken. The type is not written where the place gives the same result without it, or where either type can't be read from your source.
- C#: fewer flags are refused for a `null` in a nested conditional beside another one on the flag, and for two lambdas given to `new(…)` or `: base(…)` of a type from a package.

Check removals already merged: look for a conditional on a removed flag whose
branches had different number types, one of them nullable, or a class and its
base, and whose value went into a `var`, a calculation, `object`, or an argument
of a method with several overloads.
- C#: a controller gated as a whole by an attribute that spells the key as a literal (`[RequireFeature("old-checkout")]`) is deleted when the flag is removed as off, as it already was with the key behind a constant. The run used to stop with an engine error that blamed the rewrite, and the flag couldn't be removed.
- C#: a removal that is refused or fails after it deleted a gated controller's file puts that file back byte for byte, with its mode. The same goes for the test files deleted with it: when the run was refused halfway through that deletion, because a test reflects on the attribute, they stayed deleted. A run of the Action was not affected, since it puts the whole checkout back.
- C#: a method, local function or accessor whose only `yield` stood in the removed branch stays an iterator: `yield break;` is added at the end of its body. It used to be left without one, so it didn't compile (CS0161). Where a `throw` or an endless loop stayed at the end, the method did compile, and threw or looped when it was called, not when the first element was asked for. No `yield break;` can be added there without a warning, so such a flag is now refused, naming the method.

Check removals already merged: look for a C# method that returns `IEnumerable`,
`IEnumerator` or `IAsyncEnumerable` and lost its last `yield`. One that no longer
compiles shows in your build. One that ends in a `throw` or an endless loop
builds without a warning: check that nothing relied on the exception coming
while the result is looped over.
- C#: a variable that the removed condition declares is declared again when the code that stays gives it a new value. `if (<read> && ids.TryGetValue("a", out var id)) { … }` followed by `ids.TryGetValue("b", out id)` now becomes `ids.TryGetValue("b", out var id)`; `id = 7;` becomes `int id = 7;`; and where no single place can declare it, `int id;` goes on the line before. The flag is refused, naming the line, when the type can't be read from your source, a part of it is under `#if`, or a field of the same name is used where the variable would have to be declared. Before, the result did not compile, or, where the class has a field or property of the same name, it compiled and changed that one instead.
- C#: a kept branch keeps the type of its conditional when that type depends on a variable of an `out` argument or a pattern. `var n = <read> ? (int.TryParse(s, out var x) ? x : 0) : 2.5;` becomes `var n = (double)(int.TryParse(s, out var x) ? x : 0);`, and `<read> ? 2.5 : id` becomes `(double)id` when `id` gets another value after its `out var id`. The type of such a variable was not always read before, so `n` became an `int`.

Check removals already merged: look for a removed condition with an `out var x`
or an `is T x` in it, and an assignment to `x` (`x = …` or `out x`) later in the
same method. Without the declaration that code does not compile. If the class, or
a base class of it, has a field or a property called `x`, it does compile, and
writes to that member: declare a variable `x` there again.

Look also for a `var` whose removed conditional had one branch of another number
type, and whose kept branch uses an `out` or pattern variable. `var n = id;` left
from `<read> ? 2.5 : id` is an `int`, so `n / 2` rounds where it did not: write
the type (`double n = id;`).
- C#: a Moq setup of the flag's accessor for any key (`It.IsAny<string>()`) is no longer left behind when the xUnit fixture that has the mock calls `VerifyAll()` on it in its own `Dispose` or `DisposeAsync`, or when the fixture comes from a package, so what it verifies cannot be read. Removing the last call made that verification fail. The flag is now refused and the setup named. Apart from a base class's, a `VerifyAll()` anywhere else in another file is still not seen.
- C#: a conditional on the flag whose kept branch has no type of its own (`null`, `default`, `new(…)`, `[…]`, a lambda or a method's name) keeps the type the deleted branch gave it. `var name = <read> ? user.Name() : null` used to become `var name = null`, which does not compile, and `int? n = <read> ? Count() : default` became `int? n = default`, which is `null` where it was `0`. The run now writes `default(string)`, `default(int)`, `new Box(…)` or `(List<string>)[…]` where the place gives no type or another one, and leaves the branch as you wrote it where it means the same. A `null` that a conversion operator of yours would have turned into another value keeps its type too. Where the type cannot be read from your source and the place does not settle it, the flag is refused and the line is named. A local set to `default` or `default(T)` that the removal leaves unused is now deleted, as one set to `null` already was.

Check removals already merged: most of these no longer compiled, but some did
and changed a value without a warning. Look for a conditional on a removed
flag whose kept branch was `default`, `null`, `new(…)`, `[…]`, a lambda or a
method's name, and whose value goes where its type is not the deleted
branch's: a nullable type (`int? n = default` is `null`, not `0`), a type
that converts the value, a base type, an interface, `object` or `Delegate`,
or an argument of a method with several overloads.
- C#: for a kept `null`, `default`, `[…]` or tuple that took its type from the deleted branch, that type is read from more places: a call of a `Func<…, T>` parameter, a variable of `is T value`, the `out var` of a dictionary's `TryGetValue`, `Array.Empty<T>()`, `JsonSerializer.Serialize` and `Deserialize<T>`, and members of a generic type of your repository (`IRows<Row>.FindAsync`). The branch stays as you wrote it as an argument of overloads or of an extension method of yours that agree on the type, where the deleted branch had no type either, in `new ValueTuple<A, B>(…)` and `with { A = … }`, inside a conditional that has the type by another value, as a tuple of exactly the written types, and as an empty `[]` for `IEnumerable<T>`, `IReadOnlyList<T>` or `IReadOnlyCollection<T>`. The README says what to look for in the pull request where the run can't see a type.
- Dart: an import of an SDK library that spells its names (`import 'dart:ui' show PlatformDispatcher;`) is now removed when the fold deletes their last use. It stayed behind as an `unused_import` warning, which fails `flutter analyze`.
- Dart: a flag is no longer refused when the fold strands the last name of a `show` list written over several lines, in an import of your own code (`package:` or relative). The name is removed. If a `//` comment stands between it and its comma, the name stays and the flag is still removed.
- Dart: a flag read in a `part` file is now folded when no other file of its library mentions the flag's name, and an import the fold leaves unused is removed from the library file (not when git ignores the library file: the read is then left). Tests that override the flag or its provider are left as they are and may fail.
- Dart: one file that does not parse no longer keeps every class-held key constant whose name is repeated elsewhere. It now counts only if it spells `typedef` and the qualifying name.
- Dart: an accessor whose `switch` has an arm that may name the flag's enum entry under another name (a `static const` alias) is no longer folded.

Check removals already merged: look for an accessor of your own that switches on
the enum entry and answers one entry under a `static const` alias. If the alias
names the removed flag, the read may have had the other value.
- Dart: a key constant used as `$name` in a string is no longer deleted, which left code that did not compile. The declaration is kept.
- Dart: a flag read is no longer folded when its accessor also calls a method that always answers the same value on a `late` field (`_checker.can(flag) && _flags[flag]`), or on a field a subclass overrides. The fold dropped that call, and with it the field's initializer or the error of reading it too early.

Check removals already merged: a dropped call of this kind could have left out an
initializer your code relied on.
- Dart: a flag read through a map keyed by the enum entry (`_overrides[flag] ?? ...`) is no longer folded when your own code writes the opposite value for that entry, such as `{FeatureFlag.newCheckout: false}` or `overrides[FeatureFlag.newCheckout] = false` while the flag is being removed as on. The fold changed what the program does. Each place is listed in the pull request with its file and line, under the new reason `entry-written`.

Check removals already merged: look for a Dart flag that your own code also
sets in a map to the value the removal took away, such as
`overrides[FeatureFlag.newCheckout] = false` for a flag removed as on. Where
that write could run, the merged code no longer takes the branch it chose.
- Go: when a folded `if` declares several constants on one line (`const a, b = 1,
  2`) and the function uses an outer `b` after it, the block now stays. Its
  statements used to move up into the function, because only the first name was
  checked, and the later `use(b)` then read the constant.

Check removals already merged in Go: look for a `const` line with two or more
names that a pull request moved out of an `if`. If the function uses one of the
later names below that line, put the block's braces back.
- Python and PHP: a generator whose only `yield` stood in the removed branch
  stays a generator. It became a plain function, so calling it ran its body and
  returned `None` or `null`, and looping over the result failed. A `yield` that
  yields nothing is now added at the end of the function. A lambda or an arrow
  function has no place for one, so such a flag is refused.
- Python: a `global` or `nonlocal` statement in the removed branch moves to the
  top of the function when the function still assigns the name. It was deleted,
  so the assignment wrote a new local instead, or was deleted as unused.
- Python: a bare string no longer becomes a function's docstring because the
  statements before it were removed.

Check removals already merged: look for a generator that lost its last `yield`,
and for an assignment that lost its `global` or `nonlocal`.
- Python: a flag is refused, naming the line, when its key may reach a wrapper that cannot be proven to read it inside another value: a dictionary or list entry, a `*`/`**` splat, `functools.partial`, `map`, `getattr`, a `pytest.mark.parametrize` list, a `match` capture, a `:=`, `exec` or `locals()`. These calls were not seen, so the flag's other reads were folded while that one stayed.

Check removals already merged: search the repository for the key of a removed
flag. A place that still hands it to a wrapper inside a dictionary, a list, a
splat or `functools.partial` still asks for the flag, while the code around it
already runs as if the flag were decided.
- Ruby: removing a flag pin from a one-line `before` hook no longer leaves a stray `;`, and overlapping spec deletions can no longer corrupt a file.
- TypeScript and JavaScript: a read such as `infos.isOn('k')` is no longer
  folded when its own file visibly changes the object it goes through, whatever
  that object is: `Object.assign(infos, remote.client())` and the other
  `Object` and `Reflect` writers, `infos[k] = …`, `delete`, a second
  assignment of the name, `{ ...a, ...b }`, or `eval` in its scope. The change
  could put an `async` function there, whose Promise is always truthy.
  Handing the object on, calling its other methods and writing another named
  member still fold.

Check removals already merged: such a fold could have changed which branch your
code takes.
- **TypeScript and JavaScript: more statements that a removal ran together stay apart.** After a kept `return`, the next statement could become its value whatever it starts with: `if (<flag read>) return`, `else use(2)` and a next line `;'x'.at(use(3))` became `return'x'.at(use(3))`, and `else use(2); use(3)` on one line became `return use(3)`. After a kept `p.a = 1`, a next line `;5..at(0)` became `p.a = 15..at(0)`. An empty statement after the flag's own statement, as in `<flag read> || use(1); ;use(2);`, could end up in a `//` comment on the line above, together with the rest of its line.

Check removals already merged: the result could still compile, without a warning. Look where a removed flag had a `return` in an `if` with an `else`, and a statement on the same line as the `else` or a next line that starts with `;`: that statement may now be the value of the `return`. Look for a `//` comment that ends in code, too.
- **TypeScript and JavaScript: a removal no longer runs two statements together where the code has no semicolon between them.** With `if (<flag read>) use(1)`, `else use(2)` and a next line `;[1, 2].forEach(run)`, deleting the `else` also deleted that `;`, and the result was `use(1)[1, 2].forEach(run)`. In a longer `else if` chain the next line could be deleted with it. Statements now stay apart while the code is edited, also on one line (`if (<flag read>) { return } use(3)` became `return use(3)`), and a `;` is written only where one is needed. Some removals that were refused for this reason now go through.

Check removals already merged: the result could still compile, without a warning. In files written without semicolons, look where a removed flag had an `else` without braces and the next line starts with `;`, `(`, `[`, a backtick, `/`, `+` or `-`: that line may now be read as part of the line above it, or be missing. On one line, look for a statement that followed the closing brace of the flag's `if`.
- TypeScript: a function type annotation no longer vouches for a name, call or
  member the compiler did not check. `export const isOn: (k: string) => boolean
  = viaAny`, with `viaAny` typed `any`, folded even when it held an `async`
  function. Such a flag is now refused.
- TypeScript and JavaScript: when a typed hook's result is kept (`const infos =
  useInfos()`) and then assigned onto, passed on or otherwise used beyond
  reading its members, a read such as `infos.isOn('k')` is no longer folded,
  since the member may have been replaced.

Check removals already merged: a fold of either shape could have changed which
branch your code takes.

## 2.30.0

### Added

- TypeScript and JavaScript, with `flag-maps`: lodash's `get(state.featureToggles, KEY, false)` (or `true`) is now a read of the flag through a listed map, folded wherever it stands, when the file's own import or `require` shows the callee is lodash's `get`. A call of the same shape whose callee is not shown to be lodash's `get` refuses the flag, since it may write the flag into the map.
- TypeScript and JavaScript, with `flag-maps`: a defaults table such as `export const FEATURE_TOGGLE_DEFAULTS = { [SWAP]: false, … }` no longer refuses the flag when its entry for the flag is `false`, every key is a string or a top-level `const` of the same file, and the rest of your code only spreads the table into a listed map (or, inside a test of a test file that exports nothing, into the toggles a statement hands to `store.dispatch` through an imported action creator that only wraps them, whose module your code names only through named imports and re-exports, with no mock, whole hold of a module name your packages do not install from outside the checkout, or module remapping that may replace it, with no snapshot matcher anywhere in your code), reads it with `|| false` or `?? false`, reads its other keys or serialises it with `JSON.stringify`. The entry is deleted with the flag and listed in the pull request. Any other use of the table or of its module as a whole still refuses the flag.
- TypeScript and JavaScript: an accessor you list is now also read through redux-saga's `call` effect, `yield call(checkForFeatureFlag, KEY)`, when the file imports `call` from `redux-saga/effects` and binds that name nowhere else. The effect folds as `checkForFeatureFlag(KEY)` would; a file with that shape but no such proof refuses the flag.
- TypeScript and JavaScript, with `flag-maps`: an entry forcing the flag off in a listed map, `featureToggles = { ...featureToggles, [KEY]: false }`, is deleted with a flag removed as off and listed in the pull request; with a flag removed as on, the flag is refused and the line named, as the code would turn the flag back off.
- TypeScript and JavaScript, with `flag-maps`: a test's override keyed by a constant, `featureToggles: { [KEY]: true }` or `store.dispatch(setFeatureToggles({ [KEY]: false }));`, is stripped like `{ 'key': true }`, and a test whose title names the removed state is deleted, when the object goes to the store or mock setup only (a listed map's property, a dispatched action creator, a test constant used only there or as a `.each` row, or a same-file helper's option that it only spreads there). Handed anywhere else, it still refuses the flag.
- TypeScript and JavaScript: a new `built-workspace-packages` input (`FEATUREFLIP_BUILT_WORKSPACE_PACKAGES`, also a GitLab input and an orb parameter) names the workspace packages that `tsc` builds from their own source before your tests run, when no build script of the package itself says so (a root `tsc -b`, say). With `workspace-packages: follow`, an import of a named package is followed from its build output (`main: ./dist/index.js`) back to its source, as for a package whose own build script runs `tsc`, so an accessor's own test that imports it can be deleted like any other. A bundler config or a non-`tsc` `build*`, `compile*`, `prepare`, `prepublish*` or `prepack` script the repository shows still refuses. Named with no `tsconfig` that emits, a package is declared plain JavaScript instead: its committed files are taken to run as they are, unless an install, publish or build script of its own is anything but exactly a plain `tsc` run, another script is anything but that, a test, lint or format tool or a clean, a `tsconfig` it builds with sets an option beyond plain type-checking, module, language and output-folder ones (`outFile`, `composite`, `plugins`) or lists `references`, or its folder holds a package manager config or `binding.gyp` of its own. A package of your repository that installs a command named `tsc` refuses too. On your word, not a proof. A value that is not a package name, or the input without `workspace-packages: follow`, fails the run at start.
- TypeScript and JavaScript: a new `independent-test-files` input (`FEATUREFLIP_INDEPENDENT_TEST_FILES`, also a GitLab input and an orb parameter) lists path globs of the test files whose tests you declare each pass whatever other tests of the file ran before them, and leave no stored snapshot behind when removed. In a named file, the row of a `describe.each` table of objects that tests only a removed flag's wrapper is cut even when its test builds a real client or calls a helper the Action cannot prove harmless. The declaration covers tests, not hooks: a snapshot, a snapshot file beside the test file, a hook outside the closed form or one that can count the file's tests, or a matcher the Action trusts (`toBe`, `toEqual`, …) still keeps the row. On your word, not a proof. A glob the Action cannot read fails the run at start.

### Changed

- TypeScript and JavaScript: a test that loads the module declaring a flag's key constant inside a loader function, stores it in a property of an object local to that function and returns that object (`function loadFor(os) { const modules = {}; modules.constants = require('../src/constants'); return modules; }`), no longer keeps the constant's declaration, when the loader is called only for fixed names (`loadFor('ios').constants.OTHER`, `const { Button } = loadFor('ios')`). The module object never leaves the file and is read only by name, so the removal can delete the key constant as it would for a plain `require`.
- TypeScript and JavaScript, with `flag-maps`: a read of a listed map now folds where it is the value as well as where it is a condition: an operand of `&&` or `||` wherever it stands, a property's value, a `return` value and an arrow function's body (`useSelector((state) => state.featureToggles[KEY])`). Naming a map now states that it holds flag values only and that a read of it before it is loaded is taken as the flag's decided value; do not list a map for which either is untrue.
- TypeScript and JavaScript: a `describe.each` row testing only a removed flag's wrapper is now cut also when the wrapper itself stays (an interface declares the member, say), since the wrapper's read is folded either way. Before, such a row refused the flag.
- TypeScript and JavaScript: a setup file's `expect.extend({ … })` no longer stops a `describe.each` row from being cut when every matcher it adds has a new name (`toBeUUID`); any other spelling of `extend`, or a key the Action trusts (`toBe`, `toEqual`, …), still does. A setup path that contains the option's own name (`'./tests/setupFiles.ts'`), or the option's name in a comment, no longer makes the setup list unreadable.
- JavaScript/TypeScript: the same check no longer refuses an ES module that rebinds `require` with `const require = createRequire(import.meta.url)` (Node's own `createRequire`). That `require` resolves exactly as the file's own would, so each of its uses is now checked like a use of `require`. Another base, a `let`, an exported binding or a renamed `createRequire` still refuses.
- JavaScript/TypeScript: the same check now follows a `#…` import (a `package.json` `imports` entry) to the source each of its conditions names, instead of refusing every one, when those sources lie outside the configured directories. A pattern entry, a target that names another package or no source, a build output of a package not named in `built-workspace-packages` or one a bundler may build, or a `#…` name a compiler, bundler, Jest or Babel alias may redirect still refuses.
- JavaScript/TypeScript: the same check no longer refuses `Object.defineProperty`/`Object.defineProperties` by a computed or spread key when the target is an object or array literal written in the call, or the prototype of a class the file declares (not with `declare class`) and never reassigns: neither can be `Object.prototype`. A plain key the read relies on still refuses on any target.

### Fixed

- Check removals already merged from an earlier version for these rewrites, which this release no longer makes:
  - TypeScript: a read through a member destructured from a typed hook folded although the hook was an export other code could replace (CommonJS output).
  - JavaScript/TypeScript: an un-awaited read typed by a constructor's JSDoc folded although the setup loaded another package of your repository by name, whose code was never read.

- TypeScript: a flag read through a member destructured from a typed hook (`const { hasFeatureFlag } = useInfos()`) was folded even when the hook, or another hook it returns the value of, is an export that other code could replace. Emitted as CommonJS (`"module": "commonjs"`, a `.cts` file, Babel, `ts-jest`), every export is a property of the module's `exports` object, so `(m as any).useInfos = () => loaded` from another file makes the read return whatever `loaded` holds, a Promise included, and the folded branch was the wrong one. Such a proof now holds only when the exporting module is provably an ES module, or when every use of its module object in the repository only reads it by a fixed name. A write to a binding imported from that module (`useInfos = …`, an import a bundler alias may map there included), a default import of it used as an object, `process` used other than by a fixed member that loads nothing (the global name, or an import or `require` of `process`; any other string naming it, a re-export or `import()` included), code run from a string anywhere in the scanned files (a string a loader reads naming one of Node's built-in modules outside a fixed list of inert ones, such as `vm`, `inspector` or `worker_threads`, a string `'constructor'` where it may be a key or a `constructor` destructuring key, a `process` listener method whose result is used or whose listener may read its `this`, or the global object used other than by a fixed member that is not `eval`, `Function`, `process`, `require` or `module` included), and a function of it writing `this.<an export>` also refuse; a class constructor counts only under an ES5 `target`, and `"type": "module"` proves an ES module only when no `tsconfig*.json` in the repository compiles to CommonJS, AMD, UMD or System, no Babel config exists, and any Jest config runs in ESM mode.
- TypeScript and JavaScript: a `describe.each` table-of-objects row is no longer cut when something may count the file's tests: a hook outside the closed form (inside a `describe`, a block or an `if`, through `globalThis`, under another name), a per-test hook that calls a function or constructs anything, a table called on a `describe`/`it`/`test` that is not the runner's own (a `test.extend` fixture's, another module's), any spelling of `extend` in the file, a module the test file loads (through any specifier: a relative path, a runner alias, `tsconfig` `paths`, a workspace package) that names a hook, or a setup file or a module it loads that names `afterAll`, `globalThis`, `onTestFinished`/`onTestFailed` or gives a fixture a scope other than `"test"`. A specifier that resolves to nothing and is not a package the repository declares (`@/x` included) also keeps the row; aliases are read from every Vitest or Vite config by name from every project config a `projects`/`workspace` list or `extends` names, and from every module of the repository those configs load.
- TypeScript and JavaScript: a run no longer stops with an error after removing a flag from a file that spells `eval` or `Function` (`Function.prototype`, `new Function(…)`) and also declares a local with no value of its own (`let result;`, or a name taken by destructuring such as `const { value, done } = …`). The cleanup of names the removal left unused tripped over such a local, and the error ended the whole run, every flag included. Those locals are now kept in such a file, since code built from a string may still call them.
- JavaScript/TypeScript: an un-awaited read typed by a constructor's JSDoc no longer takes another package of your repository on trust when the setup loads it by name (`require('@acme/events')`, a `file:` or `link:` dependency, a `node_modules` link into the repository). Before, such a load counted as an installed package, so code your repository holds could patch `Object.prototype` without being read. Its source is now checked like a file loaded by a relative path. That source is the one each `exports` condition, `main`, `module`, `source`, `browser` or `react-native` names. A build output that isn't committed (`build/index.js`) is read as the source the package's own `tsconfig.json` compiles it from only for a package named in `built-workspace-packages` (and not when a bundler config or other build script builds it); for any other package such a load refuses. For a package not named there, only a TypeScript source it holds counts as itself; a committed JavaScript file refuses (a root `tsc -b`, a script, a Makefile or a CI step may write it). Name a plain JavaScript package in `built-workspace-packages` to have its committed files read as they are, unless its scripts fail a check by role. A script that runs without anyone asking for it (`preinstall`, `install`, `postinstall`, `prepare`, `prepack`, `prepublish*`, and their `pre`/`post` hooks) or builds (`build*`, `compile*`), and any script it runs through `npm run`, must be exactly a plain `tsc` run (`-p`/`-b` naming a config in the package, no environment variable, no other tool); any other script may also run a test, lint or format tool (Jest, Vitest, Mocha, `node --test`, c8, nyc, AVA, tap, ESLint, Prettier, Biome), a clean (`rimraf`, `rm -rf`), or an `npm run` of such scripts. Each `tsc` run must read only configs of the package's own folder (its `tsconfig.json` must exist) whose `compilerOptions` are all plain type-checking, module, language, JSX, emit-format and output-folder options (`outDir`, `rootDir`, `declarationDir`); any other option (`outFile`, `composite`, `tsBuildInfoFile`, `plugins`, one this does not know), anywhere in the `extends` chain, or a `references` list refuses. A `.npmrc`, `.yarnrc`, `.yarnrc.yml`, `.pnpmfile.cjs` or `binding.gyp` in the package's own folder refuses as well. For a package not named there, a missing target written with a JavaScript suffix (`main: "./lib.js"` beside `lib.ts`) refuses instead of being read as `lib.ts`. Generated sources are read as they are committed. A JavaScript file beside the TypeScript source a `tsconfig` with no `outDir` compiles into it is read as that source. A path a resolver that ignores `exports` may read (the subpath itself, a default `index.js`) that names nothing refuses, unless the package is named in `built-workspace-packages`, every script of its own passes that same check, and the path lies outside every folder `tsc` writes for it. A load whose source can't be found, a `file:` tarball, a dependency protocol other than a path, a registry or a remote source (`git+file:`, `exec:`, `patch:`), a package with `publishConfig.directory` (unless `linkDirectory` is `false`), or a `package.json` holding a field some other tool may read as an entry (`jsnext:main`, `es2015`) refuses. A plain-path dependency (`"x": "../vendor/x"`) and `file:vendor/x` count as `file:./vendor/x`.
- JavaScript/TypeScript: a Babel `module-resolver` alias key that starts with `^` or ends with `$` (`'^#(.+)': './src/\\1'`), and a webpack exact-match key written without quotes (`lodash$:`), are now read as the regular expressions they are, so a name they may match is no longer taken for a package outside your repository.

## 2.29.0

### Added

- Dart: a generated riverpod family provider named as an accessor (`isFeatureEnabledProvider`) is now read: `ref.watch(isFeatureEnabledProvider(FeatureFlag.newCheckout))` and `ref.read(...)` fold when the entry's name is the flag's key, the provider is generated for a `@riverpod bool isFeatureEnabled(Ref ref, FeatureFlag flag)` that looks the entry up in a `Map<FeatureFlag, bool>` another generated provider holds, nothing outside your tests overrides either provider, every use of either provider outside your tests only reads it (handed straight to `watch`, `read` or `listen` on a proven `ref`, its `.container`, `ProviderScope.containerOf(context)` or a `ProviderContainer` local; `.notifier` of the map provider included), and `ref` is provably riverpod's `WidgetRef` or `Ref` (a parameter of that type, the first parameter of a closure passed directly to `Provider(...)` and its `.autoDispose`/`.family` forms, or a `ConsumerState`'s `ref` when no top-level `ref` in its library or imported from your repository shadows it and no mixin it applies from your repository declares one). Only a package's top-level `test/`, `integration_test/` and `test_driver/` directories count as tests. The import of the provider's library is removed when the fold leaves it unused.
- Dart: an enum entry passed whole to an accessor you named (`flags.isEnabled(FeatureFlag.newCheckout)`) is now read as that flag in two cases. An entry holding the key is read when the accessor passes the entry's key field to a read. An entry holding no key string whose name is exactly the flag's key is read when the accessor provably looks the entry up in a `Map<FeatureFlag, bool>` of its own class, without treating that entry specially. Every other use of the entry (`case`, `==`, map keys, `values`, tests) is left in place and listed, and so is the entry, for you to delete. Every declaration of the accessor's name and of each method it forwards through must be one the proof judged, or the read is left alone.
- A Kotlin flag that no code reads is now removed instead of withheld: its enum entry and the `when` branches naming it (`Flags.X -> true` in a provider's `hasFeature`) are deleted when every mention of the entry is one of those, and the pull request lists them. An entry that is passed, compared, imported by name, aliased, iterated or spelled in Java keeps being left in place.
- That deletion is refused whenever any Kotlin or Java file could look the enum up by name or enumerate it (including through a generic helper, a method reference or a class literal), uses `EnumSet`, `EnumMap` or `.ordinal`, or spells the entry's name bare.
- Every deleted Kotlin enum entry now carries a warning in the pull request that stored or incoming data naming it (JSON, request parameters, database rows) will no longer decode, naming the serializer, persistence, framework or reflection libraries found in the checkout when there are any.
- **Python:** a test the removal leaves asserting only the removed value (`assert is_enabled(user, "k") is False` becoming `assert False`, with nothing else asserted in the test) is deleted and listed in the pull request instead of refusing the flag.
- Swift: a flag removal no longer refuses over `let items = <read> ? load(config).filter { $0.enabled } : []` when the flag is off. The empty `[]` is given the array type the called function declares (`let items: [Item] = []`) when that function is the only declaration of its name in your Swift files, is not generic and returns an explicit array type, and only `.filter` or `.sorted` follow the call. Any other shape still refuses.
- Swift: that typed empty array is also refused when any Swift file declares a function named like a chained method (`filter`, `sorted`), in an extension or a type, because it may change the inferred type, and when the dropped branch holds a comment.
- TypeScript/JavaScript: a test that loads `require(native ? "./a" : "./a.web")` (any conditional of string literals, nested ones too, given to `require`, `import()` or a runner's loader) is read as loading each branch instead of as a load the walk cannot read.
- TypeScript/JavaScript: `jest.requireActual<typeof import("./x")>("./x").member` written as an object property's value, which the parser splits into two comparisons, is parsed again on its own and read as the load it is.
- TypeScript/JavaScript: the global object handed to a function of the same file that only calls `dispatchEvent`, `addEventListener` or `removeEventListener` on it (`function send(type, target = window) { … }`), and never names it anywhere else, another parameter's default included, no longer counts as handing it on.
- TypeScript/JavaScript: the is-plain-object idiom (`const ctor = o.constructor`, compared, and its `prototype` only compared, asked `hasOwnProperty`/`isPrototypeOf`, or given to a same-file `Object.prototype.toString.call` helper) no longer counts as code that may run a string.
- TypeScript/JavaScript: a `tsconfig.json` that `extends` a published config the checkout does not install is read when the action carries that config's published options for the one version your lockfiles pin (`@react-native/typescript-config` 0.88.1 so far). `moduleSuffixes` is now followed as the compiler follows it, and a module with more than one suffix variant (`keys.ios.ts` beside `keys.ts`) is treated as unresolvable.
- TypeScript/JavaScript: a method-call write onto a value a package made (`intro.set(…)` with `const intro = useSharedValue(0)` imported from a package outside the repository) no longer counts as a write that may replace an accessor on a module, when the value's initializer takes only numbers, booleans, `null` or functions of package imports, and the value is never returned, aliased or handed to the repository's own code.
- TypeScript: a call of a plain named import (`import { isOn } from "./flags"`, or one through a `tsconfig` path alias) of the module that declares the accessor is judged like the namespace read `flags.isOn(…)`: a write that names no member onto that module, while the module is handed on somewhere, no longer refuses it. Default, namespace, `import =`, `require` and type-only bindings, a name the file binds twice, and an import through a barrel are judged as before.
- TypeScript and JavaScript, `flag-maps`: a `trusted-sources` input
  (`FEATUREFLIP_TRUSTED_SOURCES`) declares a getter of your own (`store.get`, a
  storage wrapper over `localStorage`) an outside source. A write to the map
  keyed by its result counts as an override a person sets by hand, inert once
  the flag is gone. Available in the GitHub Action, the CircleCI orb and the
  GitLab component.
- TypeScript and JavaScript: a new `isolated-test-files` input
  (`FEATUREFLIP_ISOLATED_TEST_FILES`, also a GitLab input and an orb parameter)
  takes path globs, relative to the repository root, of the test files you
  declare run in a module registry of their own. A spy or mock in another test
  file then no longer keeps a test of the removed accessor, for the files the
  globs name and for no other file. This and
  `isolated-test-mocks` are the only ways that test is deleted, because the
  Action does not infer any runner's isolation. A named file is declared to run
  in a registry of its own: no other test file is loaded into it, as a setup
  file or an import. A declared file that itself imports a test file, or an
  import the Action cannot name, keeps its test. Globs use a closed grammar
  (literals, `*`, `?`, `**` as a whole segment, `{a,b}` of literals); anything
  else fails the run at start. On your word, not a proof.
- Go: when a shared test helper pins the value being removed and hands its store to one constructor, the tests that can reach a read of the flag through it are deleted with the pin, by a closed proof, and the pull request lists each deleted test. Anything the proof cannot follow still refuses the flag.
- Go: another flag's read beside a read that decides the condition (`IsEnabled(other) || <this flag>` where this flag folds to `true`) is dropped with it, since a configured accessor call has no effect to preserve.
- Go: that deletion is also refused unless everything the deleted tests reach stays inside a closed set of shapes: reached functions and methods write only locals they allocated themselves, package-level variables are only read (compared, measured, passed to a short list of read-only standard library calls, or ranged over), and no process-wide state (the environment, the `flag` and `net/http` defaults, global loggers, signal handlers, registries) is changed.
- Go: a reached function may now also write a field of its own by-value copy of a struct (`p.f = x`, `p.f++`, one level deep, for a struct declared once in its directory, at the top level, with no type parameters, that embeds nothing), since that changes only the copy. Writes through a pointer parameter or the receiver, or deeper into a parameter, still keep the flag refused.
- Go: a reached function may return a package-level error value built from `errors.New("...")` or a `fmt.Errorf("...")` without verbs, as long as nothing else assigns it.
- Go: what the deleted tests reach includes every method of every package of your repository linked into the test binary, since a library can call one without its name being spelled (`sort.Sort`, `json.Marshal`, a driver registered in `init`). An import whose source the run cannot tell, or a function whose body is elsewhere, keeps the flag refused.

### Changed

- Dart: with more than one accessor named, an enum entry passed whole is read only when every accessor it could be handed to is proven for it. An accessor that treats the entry specially now leaves its reads through the other accessors alone too. A family provider whose function takes another enum of your repository does not count.
- Dart: a library re-exporting a package outside your repository with a `show` list no longer hides which names it brings: a read is resolved when that list leaves the name out.
- Dart: a private wrapper (`bool get _enabled => ...`) in a library that has `part` files is now inlined and deleted when it is declared in the library file itself, every part parses and no part spells its name. Any other wrapper in a library with parts is still kept.
- C#: an attribute gate (`[RequireFeature(...)]`, `[FeatureGate(...)]`) on a flag that stays off no longer refuses the flag. The gated action, or the whole controller when the attribute is on the class, is deleted together with the tests whose only subject it was, the private methods only it used, and a registration naming only the controller. Everything the run cannot prove belongs to the gated code still refuses the flag, naming the file and line. Each deletion is listed in the pull request.
- Dart: a read in a library that has `part` files is now resolved when none of its parts spells the key's constant, entry or owner, and every part parses. An import that only a part still uses is kept.
- The pull request's paragraph about enum entries now says they were left in place for you to delete.
- Dart: an import of another package of your repository (`package:models/models.dart`) is now followed when its `pubspec.yaml` proves where pub resolves it: a literal `path:` dependency inside the repository, or a member of the pub workspace the importing package belongs to. An override of the name in any `pubspec.yaml` or `pubspec_overrides.yaml` of the repository, the name declared from another source by a package outside the workspace that holds it, nested workspaces and workspace patterns still leave it unresolved. A conditional export brings the names of every alternative.
- Go: a condition such as `len(xs) > 0 && flags.IsEnabled("k")` no longer refuses the flag when the flag answers `false` (or `|| read` when it answers `true`). The engine keeps a condition whose other side holds any call, because folding it would drop the call. When that side does no work (a builtin that can be constant, a conversion, a call the run proves only reads), the run drops it with the read, and the engine then folds the branch the flag made dead.
- A Java test class with several tests whose `@BeforeEach` stubs the value a removed flag no longer has no longer refuses the whole flag. The tests that can reach the read (by a closed proof over the class under test and the test's own helpers) are deleted with the stub, and the tests that provably cannot reach it keep running; anything the proof does not follow still refuses.
- **Python:** the private-attribute fold no longer refuses a file because it calls the builtin `getattr`, `hasattr`, `setattr` or `delattr` with a literal attribute name, uses pytest's `monkeypatch.setattr` with a literal name, or mentions one of those words in a comment or docstring. A computed name, a rebinding of the name, `vars`, `dir` and `__dict__` still refuse.
- **Python:** a test class pinned to the removed value of a django-waffle flag (`@override_switch("k", active=True)` on the class) no longer keeps the flag from being removed when a test in it that pins the kept value may still reach the read. Where the class's set-up, decorators or base classes cannot all be shown to leave the read alone, or a kept test's own decorators or cleanups can reach it, that test goes with the class (or alone, when only its own window is open) instead of the run refusing. Every deleted test is listed in the pull request.
- TypeScript and JavaScript: a unit test whose whole subject is a removed
  flag's own keyless wrapper (it imports the module, calls the wrapper with
  literal arguments, and asserts only the wrapper's result or that the
  provider stub was called with the flag key) is now deleted and listed in the
  pull request, instead of refusing the flag. A test that mixes in anything
  else, or whose writes no `beforeEach`/`afterEach` resets, still refuses.
  The test is deleted only when no file of the checkout can reach the
  wrapper's object except by calling it or reading a named member of it; a
  file that mutates, wraps, passes on or re-exports it, loads the module by
  name in any other way (`require`, `vi.mock`), or holds the name in a file
  type the run does not parse, keeps the test and refuses the flag.
  A spy, mock or write in a test file other than the one holding the test is set
  aside only when the file holding the test has a module registry of its own:
  the `isolated-test-mocks` input is set, or the file is named in the new
  `isolated-test-files` input. The Action infers no runner's isolation, Jest's
  included: the accessor tests of a repository that declares neither are kept
  and listed. A test file another file imports, or any other file of the
  checkout names, keeps the test.
- TypeScript/JavaScript: a test that replaces the module declaring a flag's key constant (or a barrel forwarding it, or a module that also holds the client) no longer refuses the flag. The flag is removed, the mock is left as it is, and the pull request lists each such test with the line and the module it replaces; a dry run logs them. `isolated-test-mocks: true` now decides only which of those tests are listed.
- TypeScript/JavaScript: a Babel config or a `jest.moduleNameMapper` no longer makes every package import possibly a file of the repository. Each is read: a mapper key that matches the package, and a Babel config that is not a plain literal or uses a preset or plugin outside a short list of ones that resolve no import (or a `module-resolver` alias or root that can reach the package), still do. Whether a package can be a file of the repository is also answered through an audited published `tsconfig` base and under `moduleSuffixes`. A regular expression the repository writes (a mapper key, a `module-resolver` alias, a Vite or Vitest alias `find`, a Jest `transform` key, an alias pattern of the SDK's package) is run only when Python reads it as JavaScript does and the search is provably cheap: a key with a nested or alternated quantified group, more than four quantifiers or more than two unbounded ones (a bound over 16 counting as unbounded), a brace that is not a plain `{n}`, `{n,}` or `{n,m}` quantifier, a backreference, a named group, a lookbehind, a letter escape the two engines read apart, more than 256 characters, or a worst-case backtracking cost over the specifier past a fixed bound (measured at under 10 ms a search), is never run and counts as matching.
- TypeScript/JavaScript: a test that replaces a module the flag's read goes through (the accessor's, a client's or a hook's) with the runner's own module mock, under a literal specifier every resolver and alias reads the same way, built without the original, no longer refuses the flag. The flag is removed, the mock is left as it is, and the test is listed in the same section of the pull request as a mock of the key's module, once per file and module. A spy, a write through the module, a manual mock, `{ spy: true }`, a factory handed or loading the original, a respelled mock call and a specifier an alias or mapper may send elsewhere still refuse.
- TypeScript: a client wrapper whose flag method is written under a cast, such as `isEnabled: ((flag, options) => { const result = client.isEnabled(flag, options); return result === undefined ? true : result; }) as Client["isEnabled"]`, no longer makes every read of that name refuse as "may be a Promise". A function under `as`, `satisfies`, `!`, `<T>(…)` or parentheses is now judged as the function it wraps.
- TypeScript and JavaScript, `flag-maps`: a write to the map whose key comes
  only from outside your code (a URL parameter, `location`, browser storage,
  `process.env`), or from a test helper's callers none of whom pass the flag's
  key, no longer refuses the flag. Such a write is an override that does
  nothing once the flag is gone. Reads of the map by a key the line does not
  spell must then be ones the run can follow too.
- `flag-maps`: a generated data file (`.txt`, `.yaml`, `.yml` or `.toml`, declared
  by a `Code generated … DO NOT EDIT.`, `@generated` or `This file was
  automatically generated` header comment in its type's comment syntax, a `.gen.`
  part in its name, or a `linguist-generated` attribute) that still spells the key
  no longer refuses the flag, as long as every spelling of a listed flag map's name in the checkout is a literal read (`map['key']`, `map.key`), its own declaration or an import/export specifier of that name, or a type. The run
  never edits it, and the pull request lists it as needing regeneration. A
  generated file that holds code or declarations (including a `.d.ts`), a JSON file
  or a CI workflow, is judged like any other.

### Fixed

- Check removals already merged from an earlier version for these rewrites, which this release no longer makes:
  - TypeScript: an un-awaited read folded to a bare `true`/`false` although the accessor could return a Promise, because its declared type was trusted for a value the compiler never checked against it: a value holding a type assertion (`impl as any`), a hook returning a value typed `any`, `useContext(...)`, a package function's result, or one shared object of its module, and a wrapper returning a call through a React context.
  - TypeScript and JavaScript: a key held in an `enum` member or an `as const` property folded while some file could change the object holding it (`Object.assign(Flags, …)`, `(Flags as any).X = …`, an alias written later).
  - TypeScript and JavaScript: a test's mock was judged unable to reach a flag read although a module in reach ran a string as code through a function's `constructor`.
  - Go: an `if` whose initializer called a function was folded away with the initializer, and an explicitly instantiated generic call (`gen[int](1)`) beside a read was dropped with the work it did.

- Dart: in a run configured to a directory below the repository root (such as `mobile/lib`), an import a fold left unused (`package:` imports included) was kept, and `dart analyze` reported it. Imports now resolve from the whole repository, as they do for key constants.
- Python: code after a `return`, `raise`, `break` or `continue` that the
  removal made unreachable is now deleted as a whole, or kept as a whole when
  part of it has to stay (a `yield` that keeps the function a generator, or a
  `global`/`nonlocal`). Before, the kept part could be left reading a variable
  the removal had deleted, and the flag was refused.
- Go: an explicitly instantiated generic call (`gen[int](1)`) beside a flag read is kept when the fold drops the operand it sits in, instead of being removed with its side effects.
- Go: an `if` whose initializer calls a function is no longer folded away with the initializer. When the flag decided its condition, the flag is refused with a reason that names the `if` ("an if with an initializer … was left testing the flag's value"), not a generic one.
- Go: an assignment left unused by a removal whose value is a conversion is kept as `_ = ...`, so the build no longer fails with "declared and not used".
- Go: an `if` with an initializer whose condition the removal decides (`if v := prime(); <flag> { ... }`) is folded, with the initializer's effect kept, instead of being left standing and refused. The Action keeps its refusal of a literal `if` with an initializer as a net for any shape the engine still leaves.
- Go: a condition such as `gen[int](1) > 0 && flags.IsEnabled("k")` no longer loses the explicit instantiation `gen[int](1)` when the fold drops the condition. An explicit instantiation reads like a conversion to a generic type, so it can be a call that does work; the flag is refused, naming it, and the file is left as it was.
- TypeScript and JavaScript: a module that runs a string as code through a function's `constructor` (`(() => {}).constructor(source)()`, `({}).constructor.constructor(…)`, `fn["constructor"](…)`, or a `constructor` taken by destructuring) now counts as possibly loading a module when the Action decides whether a test's mock reaches a flag read. Before, the Action did not notice it.
- TypeScript and JavaScript: a file that only holds `Function.prototype` as a value (for example, in a list of built-in prototypes checked with `Object.isFrozen`) or reads a named member of it such as `Function.prototype.toString` no longer counts as possibly loading a module. A `.constructor` that is only compared, read for its `name` or switched on (`switch (error.constructor)`) runs nothing and does not count either.
- TypeScript/JavaScript: a generic `jest.requireActual<…>("./x")` or `vi.importActual<…>("./x")` held in a declaration (`const real = await vi.importActual<any>("./x")`, inside `vi.hoisted` too) is followed as the load it is: a write through it refuses the flag, and a module mock built from it is no longer listed as one built without the original.
- TypeScript/JavaScript: `(vi as any).mock(…)`, `vi!.mock(…)` and the like are read as the runner's own module mock, listed or refused as `vi.mock(…)` is; they were not seen as mocks at all.
- An EditorConfig section whose match could backtrack for long (several `*` wildcards over a long path) is no longer matched: where EditorConfig would decide the line width, lists are not joined.
- TypeScript/JavaScript: a Vite or Vitest alias `find` written as a regular expression with flags (`/^\.\/CLIENT$/i`) kept its pattern but lost its flags, so `i` was ignored and an alias the runner applies was read as one that does not match. `i` is now applied, and any other flag makes the alias one that may match.
- TypeScript/JavaScript: under a custom `moduleSuffixes` entry (`[".mobile", ""]`), a relative import with both `keys.mobile.ts` and `keys.ts` beside it was read as `keys.ts`; it now resolves to nothing.
- TypeScript: a name declared with a function type that returns a boolean, such as `const isEnabled: (flag: string) => boolean = …`, no longer vouches for its value when that value holds a type assertion anywhere: `impl as any`, `<any>make()`, `(c ? a : b) as any`, `c ? a : (b as any)`, `impl.bind(null) as any` or `(flag) => load(flag) as any`. The compiler does not check such a value against the declared type, so it could be an `async` function, and an un-awaited read of the name could fold to a bare literal. Such a value is now judged as if the name had no declared type. `satisfies`, `!` and `as const` keep the declared type as evidence.
- TypeScript: a hook whose declared return type says its member returns a boolean (`const { isEnabled } = useFlags()` with `useFlags(): Flags`) no longer vouches for that member when what the hook returns holds a type assertion, such as `return loaded as Flags`, `<Flags>loaded` or `c ? flags : (loaded as Flags)`. The compiler takes an asserted type on the author's word, so the member could be an `async` function.
- TypeScript and JavaScript: a key held in an `enum` member or an `as const` property no longer folds when some file can change the object holding it. A compiled enum is a plain object, so `(Flags as any).X = "other"`, `Object.assign(Flags, ...)`, `Reflect.set(Flags, ...)`, an alias written later, a function that writes it, or a container that hands it on (`export const Registry = { Flags }`) changes what every read gets, in any file, the declaring one included. Reads of the entry now fold only when every use of the object, in every file, only reads it: a member read (through `as`, `satisfies`, `!` or parentheses) that is not written, updated, deleted or called, `typeof`, `'X' in Flags`, a type, or an export again whose importers only read it. So does `for (k in Flags)` and `const { X } = Flags`. Anything else, a call's argument included (`Object.keys(Flags)`, `JSON.stringify(Flags)`: code that ran first may have replaced the builtin), `{ ...Flags }` and `Object.freeze(Flags)` too, keeps every read and the entry, and the pull request names the use. A file that takes the object through a specifier the run cannot resolve keeps them too, and so does one that hands on whole a module imported by a name only an alias can resolve (`import * as U from "~/flags"; Object.values(U)`), or by any name a Jest `moduleNameMapper`, `moduleDirectories` or `modulePaths` entry or a Vite/Vitest alias maps onto the declaring file, or that a Babel `module-resolver` alias matches. An import of the declaring file through the TypeScript `baseUrl` is followed as any other import of it is. A module object reached by a string or computed key (`(m as any)["Flags"].X = ...`) is judged as the object it names, and `const m = await import("./flags")` is followed as an import is. A `jest.mock` or `vi.mock` factory of the declaring module that only spreads the original module (`...jest.requireActual("./flags")`, `...(await importOriginal())`) still lets the reads fold, and the mock is listed.
- TypeScript and JavaScript: a read of an `as const` property through a barrel (`export { Flags } from "./flags"`) now folds when every importer of the barrel only reads the object, as a read of an enum member already did.
- TypeScript: a hook's declared return type (`const { isEnabled } = useFlags()` with `useFlags(): Flags`) no longer vouches for its member when what the hook returns was never checked against that type: a value typed `any` (`declare const loaded: any`, `const made: any = …`, a parameter, `JSON.parse(raw)`, a generic call instantiated with `any`), a `declare const` with no value, a `let`, a member read or a type assertion. Such a value could hold an `async` function, and an un-awaited read of the member could fold to a bare literal. A hook's return now counts only when every returned value is an object literal with plainly written keys, a literal, a typed `const` declared inside the hook holding one, or a call of a hook proven the same way. A hook returning `useContext(…)` or a package function's result no longer counts on the context's or the declaration file's type, and keeps its reads. A hook that returns one object shared by every call (a `const` of its module) no longer counts, since any code reaching that object (`Object.assign(useFlags(), …)`) could replace the member unchecked; a `const` declared inside the hook still does.
- TypeScript: a hook that returns a call through a React context (`return useContext(Ctx).isEnabled(key)`) no longer counts as returning a boolean on the context's type argument alone, since what a provider passes as `value` isn't checked against it. Declare the hook's return type to keep folding its reads.
- Go: an import whose last use a removal deleted is removed even when a comment or a string elsewhere in the file spells its name. The compiler reports it as unused either way, so keeping it left a pull request that did not build.

## 2.28.4

### Fixed

- TypeScript and JavaScript: a gate component, boolean gate, test provider or
  readiness guard the run unwraps no longer leaves its element's attribute
  spread over lines when it now fits. `element={<Gate>…</Gate>}` broken over
  five lines becomes `<Route path="compare" element={<ComparePage />} />` when
  that fits your Prettier width, and an object property the removal left as
  `isNew: isNew` is written as the shorthand `isNew`.
- TypeScript and JavaScript: a one-line element left in parentheses by the
  removal, in an attribute (`element={(<Page />)}`), a `return` or an arrow
  body, loses them when the joined line fits your Prettier width (or, without
  one, your EditorConfig width).

## 2.28.3

### Added

- **TypeScript and JavaScript:** an `isolated-test-mocks` input (`FEATUREFLIP_ISOLATED_TEST_MOCKS`, default `false`). Set to `true`, it declares that each test file runs in a module registry of its own (the Jest and Vitest default) that no test file is loaded by another file, and that your setup files do not load application code under a test's mocks. A test that replaces the module declaring a flag's key constant (`jest.mock("./keys", () => ({ … }))`) then refuses the flag only when its own imports, or a setup file's, may reach a read of that constant, instead of always. Reach is still worked out from your repository and fails closed (an import that cannot be resolved counts as reaching), setup files are still followed, a mock in a `__mocks__` file, a setup file, a test helper or a test file another file may load (a glob or `require.context` that may match it included) always counts, and any `isolate` option not spelled as a literal `true` counts as a shared registry. The claim is yours: if a test file's mocks can act in another test's registry, the removal can be wrong. Available in the GitHub Action, the CircleCI orb and the GitLab component.
- JavaScript and TypeScript: a test-file helper named for flags (`renderWithFlag`, `renderWithGates`) that the run took a parameter from, and that has nothing left that may carry a flag, is listed in the pull request with the other kept test lines that may still describe the removed branch.

### Changed

- TypeScript and JavaScript: a comment directly above a statement or registry
  entry the removal deletes now goes with it, whatever it says, even when
  another statement or entry follows it with no blank line, or the line below
  was rewritten too (an `if` on the deleted variable unwrapped). It used to stay
  above the next line, where it read as that line's comment. It is kept, and
  listed in the pull request, only when it names something still in the file:
  an identifier the file still declares (members of interfaces, types and
  enums included) or one in the code now below it, spelled as code
  (`ownershipEnabled`, `Banner`, or `` `environment` ``). Another flag's key
  does not keep it. Tool directives, a comment on a file's first line, licence
  and legal comments (`/*! … */`, `Copyright`, `SPDX`) and a doc comment of a
  declaration that stays are never taken. Each removed comment is listed in
  full in the pull request, and one that cannot be cut out cleanly is listed
  instead of going unmentioned.

### Fixed

- TypeScript and JavaScript: three phrases that only pointed at the removed
  flag are cut from a comment that otherwise stays, instead of the whole
  comment being listed for you to reword: a parenthetical holding just the
  key ("show the section (the `new-checkout` flag)." becomes "show the
  section."), a leading clause that only says the code does not read the flag
  ("Does not check the `new-checkout` flag; it is driven by the plan." becomes
  "It is driven by the plan."), and a `Like <name>:` lead-in naming a
  variable the removal deleted. Each is listed as a reworded comment.
- TypeScript and JavaScript tests: an emptied override argument and the helper
  parameter that carried it are now removed when the test provider is imported
  through a module that other tests mock for something else
  (`vi.mock("./lib", async (importOriginal) => ({ ...(await importOriginal()), useFlag: () => false }))`).
  A mock whose inline factory names none of the provider's names and hands out
  nothing but the module's own original cannot stand in for it, so it no longer
  keeps the argument. A mock without a factory, or one that names the provider,
  still does, as does a factory with a `__proto__` key, and any such mock
  while a file in the repository references the mocked module in a way that
  could hold its object (a default import, `require`, `import("./lib")`, an
  `import.meta.glob` or `require.context` covering it, or a namespace import
  used for anything but reading a named member). The same holds for a default argument left out of a
  function reached through such a module.
- TypeScript and JavaScript tests: an emptied override under a wrapper that
  changes only its type (`{} as Partial<Flags>`, `{} satisfies Flags`, `({})`)
  is removed with its parameter, as a plain `{}` is, when every such wrapped
  `{}` is one this removal emptied. A helper already called with a wrapped
  `{}` before the run keeps its parameter, even when the removal also took
  out an earlier parameter.
- TypeScript and JavaScript tests: when a helper loses its last parameter, the
  parameter list it leaves with one element goes back on one line where it
  fits (`(component: ReactElement) =>`) instead of keeping a trailing comma.
- TypeScript and JavaScript tests: a helper parameter whose own name appears
  in its signature only as a string or a property name
  (`flags: Parameters<typeof Provider>[0]["flags"]`) is no longer kept for
  that reason.
- TypeScript and JavaScript tests: a helper's emptied override is also
  removed when the only other use of the name holding it
  (`const FLAGS_ON = {}`) was in a test this removal deletes.
- A mock factory that loads the original module with a type argument
  (`await importOriginal<typeof import("./lib")>()`) is now read as the
  original module.
- JavaScript and TypeScript: a kept test titled for the flag's kept state is reworded in two more shapes, a `snake_case` identifier (`nav_entry_shown_when_flag_on` becomes `nav_entry_shown`) and a phrase without an article (`renders the tab when flag on` becomes `renders the tab`; only "flag" may lose its article). A bare "flag" there counts as this flag when the test's `describe` sets this flag and no other.
- JavaScript and TypeScript: a test that ran both branches and lost the part that ran the removed one also loses the alternative in its title that names it (`hides the button when the flag is off or a single environment exists` becomes `hides the button when a single environment exists`).
- JavaScript and TypeScript: a setup call just before the cut part of such a test goes with it when the kept part starts by replacing the whole answer of the same mock (`mockReturnValue` and the like, directly or through a one-line helper of the same file), instead of being left in the test doing nothing, and only when its arguments write nothing (literals, same-file builders of them, or calls listed in `side-effect-free-calls`). Any other call stays.

## 2.28.2

### Fixed

- TypeScript and JavaScript: test titles that still described the removed
  flag are rewritten in more cases. A kept test that ran the removed default,
  and whose assertions hold without the flag, loses the "when the flag is
  off" premise from its title ("shows the section when the flag is off but
  the environment is critical" becomes "shows the section when the
  environment is critical"); one that cannot lose it cleanly is listed for
  you to reword instead of going unmentioned. A `describe` label naming the
  key, `describe('Checkout page (old-checkout)')`, loses the label. A kept
  title ending in "only when the flag is on" or "when its flag is on" loses
  that clause, and "the flag" is taken to be this flag inside a `describe`
  that names its key, even where the test's code names flags in other ways.
- TypeScript and JavaScript: two test shapes no longer stop the run from
  telling which branch a test ran. One is a flag-like prop spreading a name
  the file binds (`flag={{ ...base, archived: true }}`). The other is a
  helper whose parameter type names a constant of flag values
  (`flags: typeof on`). Such a test is now judged by what it asserts, like
  its neighbours.

## 2.28.1

### Fixed

- TypeScript and JavaScript: a test whose title says a flag is off ("hides
  the triggers tab when the flag is off", "when the permanence gate is off")
  is now deleted and listed as "deleted on its title alone" even when the
  project has a second flag whose key has the same words apart from generic
  ones such as `web` or `flag` (`flag-triggers` beside `web-flag-triggers`).
  No title can name one of the pair and not the other, so that second key
  is no longer counted as a flag the title might mean. The title's own "gate"
  or "flag" also no longer matches another key's word that starts the same
  way ("gated"). Such tests used to be left in place, failing, for you to
  delete by hand.

## 2.28.0

### Changed

- TypeScript and JavaScript: a test whose title says a flag is off without
  saying which ("hides the tab when the flag is off", "when its gate is
  disabled"), or by a word of the key that another flag's key has too but no
  flag the test file names does ("when analytics is off"), is deleted again
  when its `describe` sets this flag and no other, it asserts something, and
  no word of another flag's key is in reach of what is off. It used to be
  left in place, failing, for you to delete by hand. The pull request lists
  each such test apart, as "deleted on its title alone", because the title
  may mean another flag or none: restore any that was not about this flag.

## 2.27.0

### Changed

- Python: the analysis that inlines a flag read bound to a local, and the one
  that recognises an adapter import, parse each file once instead of twice
  (the second parse only re-proved that the interpreter could read the file).
  Output is unchanged; a run over a large Python file does about a quarter less
  analysis work.
- Java and Kotlin: a top-level test class with exactly one test, whose `@BeforeEach`
  stubs the value the flag no longer has, no longer refuses the flag. The test
  is deleted with the stub, whether or not it reaches the read (and the file, when nothing else is in
  it); the pull request lists it. A class with several tests, a superclass, a
  nested class, a Spring test context, or a test or helper that stubs any mock
  or resets one itself still refuses. A re-stub hidden in another file's
  helper is not seen.
- TypeScript and JavaScript: a flag read in the middle of an `&&` or `||` chain
  (`project && showCards && <Cards />` served `true`, `a || showCards || b`
  served `false`) no longer leaves its literal behind. The chain becomes
  `project && <Cards />` and `a || b`, with every operand evaluated once and in
  the same order. A literal at the end of a chain stays.
- The engine builds its rule graph several times faster on every run, so a
  removal that rewrites many files spends less time before its first edit.
- Python: a read stored in a private attribute (`self._is_enabled = is_feature_enabled(user, "k")`)
  is folded when nothing outside its class can see it. The attribute must be assigned once, in
  `__init__` or a method `__init__` calls, in a plain class, and its name must appear nowhere else
  in the checkout. Its reads become the literal and the assignment is deleted. Any other shape,
  such as a read in another file, a second store or a computed `getattr`, still refuses the flag.
- Python: a fold that leaves a bare `return`, `raise`, `continue` or `break` followed by code reading a local only the
  removed code bound (the run deletes that local's assignment, not the unreachable code that
  reads it) now refuses the flag. A linter would report the leftover as an undefined name.
  Earlier releases wrote that code: check Python removal pull requests already merged for an
  undefined name after a `return`, `raise`, `continue` or `break`.

### Fixed

- TypeScript and JavaScript: an exported flag table (a registry such as
  `export const FLAGS = { 'my-flag': { default: false } }`) no longer keeps the
  removed flag's entry, and every test override of it, because some other file
  in the repository imports a package that cannot be resolved. In a checkout
  without installed dependencies that was every import under a `tsconfig.json`
  that extends a package (`"extends": "astro/tsconfigs/strict"`), so one Astro
  config kept the entries of an unrelated app's registry. Such an import is now
  read as an import of any module that carries the table: one that binds no
  name the table is exported under (`import { defineConfig } from
  'astro/config'`), calls a default import (`preact()`) or renders it as a
  component (`<Default />`), reads none of it.
  It still keeps the entry when it binds the table and reads it by a computed
  key, hands the module on whole, or re-exports all of it or the table's name.
- TypeScript and JavaScript: the pull request's note on a kept flag-keyed table
  entry names the file that kept it from the repository root, not by the
  runner's absolute path.
- TypeScript and JavaScript: a regular expression that spells the name of an
  exported flag table, or of a module that may carry it
  (`/node_modules\/(react|react-dom)/`), no longer keeps the table's entry.
- TypeScript and JavaScript: in a file or component script block that fails
  to parse (JSX in a block read without it), a string, regular expression or
  comment no longer hides a computed read of an exported flag table: the
  parse may have read code as text, so the table's entry is kept.
- TypeScript and JavaScript: an exported flag table keeps its entry when a
  member of a module that carries it is called through that module
  (`flags.pick(key)`, which hands the function the whole module as `this`,
  table included; a call of a name no such module has, or may inherit, still
  reads none of it), or when that module holds `this`, `module` or `exports`
  other than to store an export (compiled to CommonJS, each is the module
  itself, and so is a store of its `__proto__`). A dynamic `import()` of the
  module keeps it when such a module may export `then`, which resolving the
  load calls with the module. An MDX document's `import` and `export` lines
  are now read like any importer, and when where they end is in doubt, a
  string or comment after them no longer hides a read of the table.
- TypeScript and JavaScript: a test file's override bound to a name
  (`const on = { 'my-flag': true }`) and only handed on whole, as a call
  argument (`renderCard(props, on)`), a JSX attribute or an array element, or
  named in a type (`typeof on`), now loses the removed flag's entry like the
  same literal written in place. It used to keep the entry, and with it every
  other override and the registry entry of the flag. A spread, copy or nested
  use of the name, or a builtin that reads it whole (`Object.keys(on)`),
  still keeps it.
- TypeScript and JavaScript: an exported flag table keeps its entry when a
  module that carries it may export `then` and is loaded with `await`
  (`await require('./flags')`): awaiting the module calls its `then` with the
  module, table included.
- Kotlin: a MockK stub that answers every key with the value the flag no
  longer has (`every { behavior.isFeatureEnabled(any()) } returns true`) no
  longer blocks the flag's removal when nothing the test runs can ask that
  mock about this flag: the mock is a local `mockk<T>()` handed only to the
  constructor of the checkout's one class of that name, which keeps it
  private and only reads other flags through it, each named by a string
  literal or by an enum entry holding a different key. The stub stays as
  written. A mock handed on any other way, a spy, a key passed in, a
  property others can read, a secondary constructor or a `callOriginal`
  stub still refuses as before.
  The class must also be built by a plain call of its visible primary
  constructor (neither it nor the constructor `private`, `internal` or
  `protected`, as many arguments as parameters, no `invoke` declared on its
  companion in any file), no value of the class's name may shadow it, and the
  stub's mock must be a local declared before the stub in a block that holds it.
- TypeScript and JavaScript: a test that mocks a barrel module
  (`vi.mock('@/lib/flags', () => ({ … }))`) no longer blocks a flag whose
  read imports the flag hook or client from its own file rather than through
  that barrel. The test runner replaces a mocked module by its resolved path,
  so the barrel's mock never reaches that read. This holds only for a mock
  built from nothing: an automock, or a factory that takes no parameter and
  loads no module. A factory given the original module (`importOriginal`,
  `vi.importActual`, a spread of either), a `{ spy: true }` mock, a
  `__mocks__` file beside the barrel, a read that imports through the barrel,
  any module the read runs that names the barrel in a string (or loads a
  module in a way that cannot be read), and a Jest
  `moduleNameMapper` or bundler alias that sends either name elsewhere still
  block it.
- TypeScript and JavaScript tests: a helper's emptied override argument is now
  removed where it is not the helper's last parameter
  (`renderConfig({}, "env-2")` becomes `renderConfig("env-2")`, `renderConfig({})`
  becomes `renderConfig()`), where the argument is a name bound only to `{}`
  (`const ON = {}`; the name goes as a stranded local), and where the helper only
  forwards the parameter as the last argument of a call to another function in the
  same file whose parameter defaults to `{}`. Every call must pass `{}` there, and
  a shared name or a read inside a function the helper builds goes only when the
  receiver is the SDK test provider or a component that does nothing with it but
  pass it on. Anything else is reported as before.
- The parameter stays when its name is spelled anywhere else in the helper's
  signature (a later parameter's default or type, the return annotation such as
  `asserts flags`, a type parameter's constraint), when its type names one of the
  helper's type parameters, and when a forwarded callee reads `arguments` or
  calls `eval`.
- A helper with a JSDoc block above it that types it (`@type`, `@template`,
  `@typedef`, `@callback`, `@satisfies`, `@overload`) or names the parameter keeps
  the parameter, last or not: in a JavaScript file the block is the signature's
  type, and a stale `@param` would be left behind.
- TypeScript and JavaScript: a comment directly above a statement the removal
  deleted (a local that held the flag's value, inlined into its one use) goes
  with it even when another statement follows with no blank line, if it names
  what the statement declared: a name it declares (never one it only reads),
  spelled whole, or the
  flag key's words as a run (`flag evaluation analytics`). It must spell nothing
  the next statement is called and speak of one thing: a word they merely share,
  a list (`:` before a list, `then`, a comma before `and`), `both`/`these`/
  `flags` or a heading keep it. Only one plain sentence goes this way: it starts
  with a capital letter or the declared name and holds none of `@ # = : ; /`,
  a comma, a dash, a bare `and`, `or`, `plus`, `then`, `with` or `followed`. A comment with a tool directive on any
  of its lines (`global`, `exported`, `eslint-env`, `v8 ignore`, `istanbul`,
  `prettier-ignore`, webpack magic comments, …) is always kept.
- A comment above a flag's deleted registry entry, where another entry follows
  with no comment of its own, goes with the entry on the same evidence. A
  heading over several entries stays. Such a comment may run to several
  sentences, and say `and`, when every sentence names the entry's key words and
  none names another key of the table; a parenthesised issue number is ignored.
- A call of a test helper declared in the same file (`createWrapper({})`, its
  parameter defaulting to `{}`) loses the argument the removal emptied, even
  when the repository has a test-runner configuration that mocks or remaps
  modules. Such a configuration acts on what a file imports, and nothing
  imports the test file that declares the helper. A spy on the helper's name
  still keeps the argument.
- The pull request's note about code that still handles a refusal the removal
  deleted no longer lists a markup attribute that is only styling or a path
  (`className="flex min-h-[50vh] items-center justify-center"` in a deleted
  loading wrapper), which is no message a consumer could handle. Text
  attributes such as `data-tip` or `message` are still listed.
- TypeScript and JavaScript: a test of the removed branch is proven by its
  kept-branch twin when the two differ only in the argument a helper takes
  for the flag (`renderWithFlag(false)` against `renderWithFlag(true)`), and
  when the twin asserts the element through `expect(screen.getBy…(…))` with
  any matcher (`toHaveAttribute`, `not.toBeDisabled`): the query alone
  asserts the element is there. Such a test is deleted when its title says
  it is about the flag being off, now including a title written as one
  identifier (`nav_entry_hidden_when_flag_off`), which used to be named in
  the pull request and kept, failing.
- TypeScript and JavaScript: a test that renders the removed branch and then
  the kept one with nothing unmounted between (a second `render`, or a
  `rerender` passing the kept value) is no longer taken for a test of the
  kept branch. When its removed-branch half asserts what only that branch
  does, the flag is refused naming the test, instead of the test being left
  to fail.
- TypeScript and JavaScript: a test whose title says this flag is off, that
  runs the removed branch and asserts anything (a spy read included), is
  deleted even when no kept-branch test beside it pairs with it. It used to
  be refused over, or named in the pull request and left to fail. What the
  title says is off must be this flag's key or all of its words (not part
  of a longer key, such as `web-sidebar-nav` for `web-sidebar`), or a run
  of its words including one no other flag's key has in any inflection,
  followed by "flag", "toggle" or "gate". A bare "the flag", "its
  gate" or "the feature" never counts, since it may be another flag or none,
  and neither does a word another key has too: such a test is named in the
  pull request as one that may describe the removed branch, to delete by
  hand if so. A test whose every assertion holds on the kept branch too
  stays. A module mock returning a literal no longer stops this.
- TypeScript and JavaScript: in a test that runs both branches with an
  `unmount()` or `cleanup()` between them, the part that ran the removed
  branch is cut even when nothing proves it fails, and the cut part may
  render through a same-file helper that only declares and returns. Such a
  test used to be refused over. Locals only the cut part read go with it,
  and the cut is not made when one of them might do something on its own.
- TypeScript and JavaScript: a test that renders the removed branch, asserts
  there, then switches the flag to the kept value through a setter
  (`act(() => setFlags(FLAGS_ON))`) is deleted, and listed as switching the
  flag mid-test.
- TypeScript and JavaScript: "while the flag is dark" counts as the flag
  being off in a test that pins the flag to `false` itself.
- TypeScript and JavaScript: a same-file test helper, top-level or in a
  `describe`, that only deleted or cut tests called is deleted with them
  instead of being left unused; one exported, in an `each` table or named in
  a string stays.
- TypeScript and JavaScript: a test whose closing `});` carries a comment is
  deleted with the comment instead of silently staying; one sharing its line
  with code refuses the flag.
- TypeScript and JavaScript: deleting two or three tests that sit side by
  side at the end of a `describe` no longer cuts into its closing brace.
- TypeScript and JavaScript: a title naming a longer key that extends this
  one ("when web-sidebar-nav is disabled" while removing `web-sidebar`) no
  longer gets that test deleted, and neither does "the report flag is off"
  while another key has "reports".
- TypeScript and JavaScript: a render helper declared inside a `describe`,
  `it` or hook callback (`const renderPage = () => render(<Page />)`) is
  removed when the removal deleted its last caller, instead of failing the
  repository's `no-unused-vars` lint. A callback has no name to match its
  scope by, so the helper is matched by its own name: only when the file
  declares it exactly once before and once after the removal. A helper that is
  still called, one declared twice, and one that was already unused before the
  removal stay. A declaration whose value is an arrow function or a function
  expression is deleted whatever its body calls, since creating a function
  runs none of it.
- TypeScript and JavaScript: in a file with JSX that is not proven to use the
  automatic runtime, a Testing Library import (`cleanup`, `render`, `screen`,
  `fireEvent`, …) that a deleted or trimmed test stranded is removed from a
  named import that keeps other names. Testing Library exports never build
  elements, so the classic-runtime guard no longer holds them back; any other
  package's specifiers, and a name a `@jsx` pragma or compiler option gives as
  the factory, are still kept.
- TypeScript and JavaScript: a local the file's classic-runtime JSX compiles
  every element to a call of (`const h = …` with `jsxFactory: "h"` or a
  `@jsx h` pragma, `jsxFragmentFactory` likewise) is no longer removed as
  unused when the removal deleted the last `h(…)` call it spelled; the elements
  still call it. And a function-valued local stays in a file that spells `eval`
  or the `Function` constructor, which can call it by a string.
- TypeScript and JavaScript: a `.tsx` (or `.js`) file that reads a flag
  through a key constant declared in a `.ts` file is now rewritten even when
  a comment in it spells the flag's key (`/** Keeps the page in step with
  'my-flag'. */`). The comment used to keep the file out of the pass that can
  fold that read, so the read stayed while the flag's other reads, test
  overrides and tests were removed.
- TypeScript and JavaScript: such a file holding a longer value that
  contains the key (`'my-flag-v2'`), or reading a property named like a
  wrapper of the flag (`props.useMyFlag()`), is now rewritten too. Both used
  to count as the file's own pass taking it.
- TypeScript and JavaScript: when such a file holds the key, names another
  file type's key constant or calls another file type's wrapper, in code, the
  flag is now refused, naming the file and which of these keeps it, instead
  of being removed everywhere but that read.
- The dry-run diff shows a file that more than one language's pass changed
  once, from the original file to the result, instead of once per pass.

## 2.26.0

### Added

- TypeScript and JavaScript: `flag-maps` now also reads a member of a listed map whose name is the flag's key (`config.featureToggles.newNavigation`), for a key that is a plain identifier. It folds in the same boolean positions as `featureToggles["newNavigation"]`, and the same whole-checkout key accounting applies: a write of the member (`featureToggles.newNavigation = true`), an object holding the key as a property name (`{ newNavigation: false }`), or any spelling of the key the fold leaves behind refuses the flag. Before, such a read was not recognised and the run reported that nothing matched.
- **C#:** an xUnit `[Theory]` whose `[InlineData]` rows choose what a substituted service answers for the flag, through a lambda handed to a test factory (`factory.SubstituteService((IFeatureService f) => f.IsEnabled("new-checkout").Returns(on))`, or `SubstituteService<IFeatureService>(f => …)`), no longer refuses the flag. The rows of the removed value are deleted, the lambda becomes `(IFeatureService f) => { }` (the substitution stays, answering every other read with its default), and a theory left with one row of its only parameter becomes a `[Fact]`, or goes when no row is left. Only for NSubstitute's `Returns`, a lambda parameter typed as the accessor's interface by its annotation or the call's type argument, a factory method your repository declares only with one `Action<T>` parameter, `true`/`false` rows, and a parameter read nowhere else; anything else is refused as before.
- **C# attribute gates:** removing a flag served `true` now also deletes a unit test whose only subject is the gate attribute the run deletes (it looks the attribute up on the gated method by reflection, asserts it is there, and checks it against a substitute stubbed for this key), and lists it as a deleted test. Any other code that reflects on the deleted gate and mentions the gated class refuses the flag, with the file and line named, instead of being left to fail.
- **C# attribute gates:** a reflection on a method declared in a class that derives from one of yours no longer refuses when nothing it can read carries this flag's gate. Only the gate attribute types the run deletes count, and only in a type position: a read method passed as an argument no longer refuses.
- **C# attribute gates:** a removal that deletes a gate attribute now refuses when anything in your repository may read that attribute in a way the run can't follow: an alias, `nameof`, a string of its name, `is`/`as`, a read through its base type, or an untyped `GetCustomAttributes()` of a member that may carry the gate. Before, those were left to fail once the gate went.
- **C# attribute gates:** an untyped attribute read whose subject resolves to a known set of types none of which carries this flag's gate no longer refuses: a shared authorization sweep over `typeof` literals, test data rows (`[InlineData]`, `[MemberData]`, `TheoryData`, `[ClassData]`) or a namespace of `Assembly.GetTypes()`, through helpers called only by name. A comparison of an attribute's exact type with other types (`a.GetType() == typeof(T)`, `knownTypes.Contains(a.GetType())`) no longer refuses either, and `Enum.IsDefined(value)` is no longer taken for an attribute read.
- **C# attribute gates:** a local or parameter is only followed to the value it was given when every mention of it is a plain read: one passed `ref`, `out` or `in`, aliased by a `ref` local or return, or whose address is taken may hold another type by the time it is read, and the reflection on it refuses the flag. A collection is followed only when its contents cannot change before the read: every mention is a `foreach` over it or a read-only query (`Where`, `Select`, `Any`, `First`, `Count`, `ToList`…); writing an element, `Add`, `SetValue`, an alias or passing it on refuses.
- **C# guards:** a key constant kept in a guard's branch beside a sink no longer refuses because a private helper elsewhere reads a key its callers hand it, when every call of that helper passes a constant, literal or default that is not this flag's key (an endpoint group applying `RequireFeature(featureFlagKey)` for other flags).
- **Go:** an accessor that wraps PostHog's `IsFeatureEnabled` folds when its body is the PostHog read and nothing else: kill switches on a `bool` field of the wrapper that answer `false` (with logging before the return), a `posthog.Groups` built from a map parameter, the `FeatureFlagPayload{Key: string(flag), DistinctId: …, Groups: …}` read, `if err != nil { return false, fmt.Errorf("…: %w", err) }` guards, and `string(json.Marshal(state)) == "true"`. A wrapper that adds anything else, a payload field such as `OnlyEvaluateLocally`, or a type of yours that may be the PostHog client still refuses.
- **Go:** an accessor that reads an in-memory store built on `sync.Map` folds when the store keys its boolean entries as `<id> + ":" + string(flag)` everywhere it reads and writes them; entries that never hold a `bool` (payloads, variants) may use any key. A boolean entry written under another key shape, any other `sync.Map` operation or conversion, or production code that sets the flag being removed in the store by name, refuses.
- **Go:** the setter methods of such a store (`m.SetFlag(FlagX, id, true)` on a value typed as the store) are resolved as test setters without the `test-setters` input: a pin of the value that stays is removed, and a test that pins the value that goes is deleted. A pin the removal cannot decide refuses the flag, naming it, instead of leaving a test that fails.
- **Go:** an accessor that reads your own flag registry folds: every value it returns is a lookup of the key (a per-tenant value under `if found`, a `bool` field of the registry entry such as its `Default`, or a literal for a key the registry does not hold), every lock it takes is released on each path, and the registry is a package-level map set by a literal and written only by registering entries under a literal or constant key. The flag must be in the registry's literal itself (a key constant declared once), no file may reach the registry's package with `//go:linkname`, and no production code may set it in the store's values by name (a setter handed the flag's name at run time is fine). Before, such an accessor refused every flag read through it.
- TypeScript and JavaScript: an accessor that returns an object holding the flag's value in one member (a hook returning `{ isReady, value }`) can be declared with that member, `accessors: useBooleanFlag.value`. Reads of that member (`useBooleanFlag('k').value`, `const { value: enabled } = useBooleanFlag('k')`, and a `const` read only through `.value`) are folded; any other read of the flag through the accessor refuses the flag with the file and line.
- **TypeScript and JavaScript:** a new `ready-members` input names the member of an accessor's object result that says its value is ready, such as `useBooleanFlag.isReady`, for an accessor that `accessors` declares with its value member (`useBooleanFlag.value`). Once the flag is removed there is nothing left to load, so a read of that member through the removed flag's key folds to `true`. It folds in the same shapes as the value member. `const { value: enabled, isReady } = useBooleanFlag('k')` becomes one declaration per name, so `if (!isReady) return null;` folds away. Without the input, such a read still refuses the flag. A name that `accessors` does not declare with a member fails the run, and so does the value member itself.

### Changed

- TypeScript and JavaScript: a property read beside a literal the removal decides is now dropped with it. `item.href !== "/compare" || <read>` served `true` becomes `true` (and a `.filter` callback reduced to `true` takes its `.filter` call with it), and `if (cfg.test && <read>)` served `false` is deleted instead of refused. A property read is taken to be a plain field read: a getter's side effects, and the error a read of `null` or `undefined` throws, are not kept. An index (`a[k]`) or a call still keeps the literal.
- TypeScript and JavaScript: once the flag's overrides are stripped, a test that
  pinned the flag to the removed branch and now does exactly what its twin for the
  kept branch does (same `describe`, same `it`/`test`, the same body token for token)
  is deleted with the comment directly above it, and listed with its twin's title.
  Two tests that became identical any other way (both pinned the same branch, or the
  file stores a snapshot anywhere) stay, and the pull request names the pair under its
  own heading.
- TypeScript and JavaScript: a test that runs the removed branch, whose title says a
  flag is off ("has no Triggers tab when the flag is off") and whose `describe` sets
  this flag and no other, is now named in the pull request when nothing proves it
  fails, under "kept tests may still assert the off branch". It used to stay
  unreported, and could fail once merged. One whose every assertion is one the
  kept-branch tests beside it make the same way is not listed.
- TypeScript and JavaScript: a `const` holding the flag's override outside any test
  (`const FLAGS_ON = { 'k': true }`) no longer stops every test in the file from being
  judged by what it does. A test that reads it is left to its title, and the others
  are judged as usual.

- TypeScript and JavaScript: a test file left as it is because a comment elsewhere still
  names the flag now has each test it would have removed (its title says it tests the
  removed branch) named in the pull request, instead of kept without a word.
- JavaScript: a flag read through a member the class's constructor sets (`this.flags.isEnabled("new-checkout")` in a method, with `@param {(key: string) => boolean} deps.flags.isEnabled` on the constructor and `this.flags = deps.flags` in its body) now folds like a read through a JSDoc-typed parameter, when nothing can run the class's methods on another object or replace that member. The class must extend nothing. The class's own file, and every file that loads it by a plain string through any loader, must only construct it, call its methods through an instance and read its static members, and must not contain any prototype, property-definition, `Object.assign`-style copy, computed-member, `Reflect`, `Proxy`, `extends` or `.call`/`.apply`/`.bind` primitive, whatever it is applied to. No file may write, copy or delete a member of that name, define a getter or setter an instance could inherit (only a definition under a plain string key that is none of the class's names, or of a value, `{ value: v }`, is allowed), re-parent anything but a function it declares, reach `Object` or `Reflect` by a computed name or through `.constructor`, hand `Object.prototype` to anything but a read-only `Object` static such as `Object.getOwnPropertyNames`, or walk Node's module registry (`require.cache` beyond clearing it, `require.main` beyond `require.main === module`, `module.children`, or any member or destructured key named `_load`, `_resolveFilename`, `_extensions`, `mainModule` or `moduleLoadList`). `process` may only be read for a listed member such as `process.env`, `process.argv` or `process.on(…)`, never destructured, held by another name or handed on, and the global object only as `globalThis.x`. Code run through `vm` must be one plain string literal, itself checked like a file and naming no `require`, `module`, `process`, `globalThis` or `import`, run in a context of its own holding only literals, or one the function only writes literals, `undefined` or its own parameters into, for code limited to string and array methods by name, number indexes, one-expression arrows and `Array.from` (`'Array.from(text.matchAll(re), (m) => m[1])'`); `node:module` may only provide `createRequire`, called or `.resolve`d; other built-in modules load only from a list that cannot run text as code in the process (`fs`, `path`, `crypto`, `child_process`, …; `v8` without `setFlagsFromString`), so `inspector` or `repl` refuse; `require` may be handed on only straight into a constructor or function of your repository that destructures it by its key, and is then only ever called (such a class extends nothing and only ever uses `this` as `this.name`, and the instance built is only held by a `const` (an exported one too, followed into every file that imports it), exported, or used as `m.name` for any other name, in every file that loads it); a relative `require` or `import`, quoted or as a template with no `${…}`, must name a file of the checkout, JSON or a checked source, found in Node's order (`.js` before `.json`; a `.d.ts` file never counts), and a loader may not be handed a `#…` import alias, an absolute path, the name of the loading package itself, or a name a `paths` or bundler alias redirects; in a file that is not strict, a plain function's `this` is never returned, destructured, indexed by a computed key (but a parameter of an object-literal method) or read for `process`, `constructor` and the like; and `import()` only takes a plain file or package name. The class must be exported, so a `<script>` tag cannot make it a global. Before, every such read was refused when any declaration of the accessor's name in the repository could be async. The README lists the conditions.
- Ruby, PHP and Swift: a test whose only assertions the removal turned into ones that
  can only fail (`expect(true).to be(false)`, `self::assertFalse(true)`,
  `XCTAssertTrue(false)`) is now deleted whole, and listed in the pull request,
  instead of refusing the flag. It goes only when nothing else in it asserts,
  deleting it leaves no `let`, helper or data provider unused, its group keeps a
  test (an RSpec `describe` or `context` it leaves with only helpers and hooks goes
  with it, and is named), nothing else in the checkout names it, it overrides
  nothing, is not skipped, pending or run only under a condition, and defines no
  constant, class or module. Anything else still refuses the flag, naming the
  assertion.
- Go: when a flag read through an in-memory flag store is removed with `true` kept, the pull request now names every test package that reaches a read of the flag, unless each store its tests build is set to `true` for every id on the very next line. Those tests read the store's `false`, which was the removed value, and may now fail.
- **C#:** a stub of the flag on the parameter of a lambda handed to a test host factory (`factory.SubstituteService<IFeatureService>(featureService => { featureService.IsEnabled(Keys.X).Returns(true); })`) now counts as a stub when your repository declares its own `IsEnabled`: the parameter takes the call's type argument when the factory method is declared only as `SubstituteService<TService>(Action<TService> …)`. While a read of the key survives the removal, a stub answering the kept value is kept with the key written out, so the host keeps answering it; one answering the removed value still refuses the flag.
- **C#:** a test class whose setup (constructor, NUnit `[SetUp]`, MSTest `[TestInitialize]`) stubs the flag to the value being removed no longer refuses the flag. Every test of the class ran the removed branch and is deleted with the stub, except tests that stub the kept value themselves, which stay without that stub. Classes whose stubbed answer could reach other tests (fixtures, base classes, `partial` or nested classes) still refuse.
- **C#:** a private test helper that stubs the flag to the value being removed (`.Returns(true)` while removing with `false`) now deletes the tests calling it, unless a test stubs the kept value itself after the call, and the helper's stub goes. A helper stubbing with its own `bool` parameter now also deletes a test whose call takes the removed value from the parameter's default, instead of refusing the flag.
- Ruby and Swift: a test that asserts other things too no longer refuses the flag
  when the removal turned its assertion of the flag's value into one that can only
  fail (`expect(Flags.enabled?(:k)).to be(true)` becoming
  `expect(false).to be(true)`, `#expect(client.isEnabled("k") == true)` becoming
  `#expect(false)`, `XCTAssertTrue(false)`). That assertion shows the test ran in the
  state the removal deletes, so the whole test is deleted, like a test asserting
  nothing else, and the pull request lists it with that assertion. Only a whole
  statement directly in the test's body whose subject is the flag's own read,
  compared with `true` or `false`, counts; anything else still refuses the flag,
  naming the assertion.
- **TypeScript and JavaScript:** the accessor's own unit test is left in place for an accessor declared with its member. It is the test that calls `renderHook(() => useBooleanFlag('k'))` with the flag's key as test data. The pull request lists the file as kept, and the key stays in it. This applies only when all of the following hold:
  - the transport is mocked: a LaunchDarkly SDK module mock (not unmocked, and not built from the original module), or a `fetch` stub that installs a fake never calling the real `fetch`, for the whole file or earlier in the test;
  - every use of the key in the file is such a call, a property name or a `const` used only that way;
  - the file exports nothing;
  - the file loads only test packages that are third-party dependencies, and files whose imports, followed all the way, never spell the key and reach no path alias or package of your own repository.

  Otherwise the test refuses the flag, as it did before.
- TypeScript and JavaScript: a flag read through a namespace import or a `require` of one of your modules (`labs.isSet('k')`) is judged by the declarations it reaches and by the writes that name the member. A declaration of the same name in another module, or a computed write the action cannot trace to that module, no longer refuses the flag. Handing the module itself to a function (also as `F || {}`, a ternary's arm or `o = F`), writing to it under a computed key wherever it was stored (`global.flags`, a bare `flags`, a local object), a write that names the member however its key is spelled (``o[`isSet`]``, a `const` key, a nested key of `_.merge`), and code run from a string still refuse it.
- JavaScript: a JSDoc `@param` with a function type types a read's receiver the way a TypeScript annotation does, for a documented parameter of the function holding the read (`@param {(key: string) => boolean} client.isEnabled`). A member a constructor sets (`this.flags`) is not typed by the constructor's JSDoc.
- TypeScript and JavaScript: an object property, field or method that only returns booleans and reads of the same accessor (`isSet: (flag) => labs.isSet(flag)`) no longer counts as a declaration that may return a Promise unless one of those reads may.

### Fixed

- Check removals already merged from an earlier version for these rewrites, which this release no longer makes:
  - TypeScript and JavaScript: parentheses around an operand starting with `{`, `function`, `class`, `async function` or `let[` were dropped where that start changes what the code means (at the start of a statement or an arrow's body, after `export default`).
  - JavaScript and TypeScript: a read through a namespace import or a `require` of the module folded while another file loaded that module through a loader the action does not follow (`require` under another name, `module.require`, `createRequire`, `require.cache`, and similar).
  - TypeScript and JavaScript: a removal went ahead while a test still asserted that something was called with the flag key (`toHaveBeenCalledWith('my-flag', …)`, Sinon `calledWith`), so that test failed.
  - Go: an import a fold left unused was deleted although its package did work on load, so that work stopped; and an unused dot import stayed behind and broke the build.
  - C#: a key constant was deleted while a gitignored generated `.cs` file still read it (CS0117); a test verifying the accessor was called with any key was kept, or deleted while evaluating it ran the test's code; and a test double's stub of the kept value was deleted while a read of the key remained, so a test reaching that read failed.
- TypeScript and JavaScript (JSX): a gate such as `{enabled && (<Settings … />)}` whose element held a comment anywhere inside it (for example in an attribute's value) was left as `{(<Settings … />)}` once the flag was removed. The container now goes and the element is re-indented, as it already was for an element without comments. A comment directly beside the element in the container still keeps the container.
- TypeScript and JavaScript: a pair of parentheses a removal left around an `||` inside an `||`, or an `&&` inside an `&&` (`((a && x) || (b && y)) || c`), is now dropped, as Prettier writes it.
- TypeScript and JavaScript: `a > 0 && b < 9 && <read>` served `true` now becomes `a > 0 && b < 9` wherever it stands, as a single comparison already did: an `&&` or `||` of two comparisons, `!`, `in` or `instanceof` operands is a boolean in any position.
- TypeScript and JavaScript: a removal no longer drops the parentheses around an operand that starts with `{`, `function`, `class`, `async function` or `let[` where that start changes what the code means: at the start of a statement, at the start of an arrow's body, and after `export default` (where a bare `function` or `class` declares rather than evaluates). `(k) => (<read> || { sm: 8 }[k] === 8) || d` served `false` became `(k) => { sm: 8 }[k] === 8 || d`, which opens a block and does not compile; the parentheses now stay.
- **Python (`trusted-accessors`):** a call of a trusted accessor is no longer judged as unresolved because the name it starts from is spelled inside an `except` handler of the same scope without being bound there, such as a keyword argument (`report(features=[])`) or a plain read in the handler's body. Only the handler's `except … as name` target, or a binding in its body, still leaves the call judged.
- **Python:** a run no longer misses a read of the flag whose key reaches the accessor through a local: a list, tuple or dict holding the key, a loop or comprehension over one, a starred unpacking, a `with` target, a conditional or a default (`keys = [KEY]; for k in keys: has(k)`). Such a flag could be folded, and its key constant removed, while that read stayed; it is now refused.
- **Python:** a call of a wrapper is no longer judged as handing the flag's key because a parameter or local it is handed (`has(value)`, `for name in names: has(name)`) shares its name with a constant elsewhere that holds the key. A name the calling function binds itself now holds only what its own bindings there give it, followed through the locals they read in turn, so a flag whose other reads go through a wrapper this cannot judge (or a trusted one) is no longer refused for it.
- TypeScript and JavaScript: a test titled as one identifier, with no spaces
  (`nav_entry_hidden_when_flag_off`, `hiddenWhenOldCheckoutOff`,
  `renders-toggle-off-icon`), whose words say it tests the removed branch is now named
  in the pull request instead of kept without a word. It is never deleted: its words
  can as well be a component's or handler's name (`rendersToggleOffIcon`,
  `callsOnToggle`).
- TypeScript and JavaScript: a `beforeEach` that sets the flag through a helper of the
  same file (`beforeEach(() => prime())`) now leaves the tests under it alone, as one
  that sets it directly does.
- A comment anywhere in a changed file that names a local the run removed
  (`// Like criticalEnabled: …`) is now listed in the pull request. Only a comment
  beside the change was before. A word of a deleted comment (`TODO`, `API`) no longer
  counts as such a local, beside the change or anywhere else.
- TypeScript and JavaScript: a flag read through a `flag-maps` map only in a position the run does not fold (`const on = Boolean(toggles["new-nav"])`) is now refused, instead of the run reporting that nothing matched. The same read beside a read the run does fold through an accessor (`client.boolVariation("new-nav", false)`) also refuses the flag now; before, the accessor read was removed and the map read was left reading a flag the removal deletes.
- **Go:** when a deleted test line was the last use of one name of a several-name `:=` (a test setter pinning the value that stays, after `org, ok := orgOf(t)`), the name is now written `_` (`_, ok := orgOf(t)`) instead of the flag being refused for a local that is declared and not used. This matches what already happened when the fold itself left such a name unused. A declaration that would then declare no new variable is still refused.
- **Python (django-waffle):** a test class pinned to the removed value no longer refuses the flag only because one of its tests pins the kept value with a `with` in its body. When anything outside that `with` is more than one of the runner's pure assertions or `self.subTest`, handed literals and loop names, the test ran the removed value too and goes with the class. When the `with` sits in a loop over literal rows (a literal list, `itertools.product` of literal lists, or a list the test class binds once and the repository's code only ever spells as a loop's `self.NAME` or `Class.NAME`, or in a string that is only compared, asserted, printed or logged, or held by a group of modules that can look no name up, `__subclasses__`, `__globals__`, `f_globals`, `__setattr__` and `parse_args(..., namespace=obj)` included), with each name the loop binds bound nowhere else in the test, and nothing else outside it runs code, the test is kept and loses its pin, as a kept test pinned by its decorator is.
- **Python (django-waffle):** for a test class that stays and loses only some tests, a Python string naming the class followed by one of the data attributes it keeps (`"CheckoutTests.WIP"`), or an f-string outside test code naming it followed by a placeholder (`f"CheckoutTests.{registry}"`) whose every value is a known string literal naming such data and no deleted test (a module-level name the f-string reads counts when it is bound only to literals, other files only read it as `module.NAME`, and no file that can reach the module writes an attribute through a name that is not one plain string literal), in a file that runs no command or test runner, no longer counts as a mention that could select a deleted test, as long as no deleted test is named anywhere else in the repository (other than as a `.py` module file).
- JavaScript and TypeScript: a flag read through a namespace import or a `require` of the module (`flags.isOn("new-checkout")` with `const flags = require("./flags")`) is now refused when another file loads that module by a loader the action does not follow and so cannot see writes through: `require` under another name (`const r = require; r("./flags")`), `module.require`, `require.main.require`, `process.mainModule.require`, `createRequire(…)("./flags")`, `require.cache[require.resolve("./flags")]`, or a template or escaped specifier (`` require(`./flags`) ``). A loader other than `require` and `import()` themselves (`module.require`, `require.main.require`, `process.mainModule.require`, `createRequire(…)`, `Module._load`, `require.resolve(…, { paths })`) may resolve from another folder or load a folder whose `package.json` `main` is the module, so any call of one anywhere in the repository with a relative, absolute or computed path now refuses the read. Only `require('…')`/`import('…')`/static imports are resolved: any other call handed a path naming the module's file refuses the read whatever is called, and in a file that touches Node's module machinery (`module`, `require.main`, `arguments`, `Reflect`, …) so does any call that spells `require` and is handed a computed value. That machinery leaving its file now refuses the read too, since it may be read back under any name: stored under a property key (`exports.load = require`, `{ load: module.require }`, `this.load = require`, `global.load = require`) or handed on (`module.exports = module`, an argument, an array, a return value). The exception is `require` handed in an object literal straight into a constructor that destructures exactly that key, declares it as an undecorated class field and only ever calls it (in TypeScript, only when `useDefineForClassFields` is in effect, explicitly or through a `target` of ES2022 or later; and never when a Babel or swc config, or another tsconfig or jsconfig that may compile the file, could emit fields as assignments; a config compiles the file when its files pull it in by any import, `require`, `/// <reference path>` or `types`, JSDoc `import('…')` type, `#` import or `@jsxImportSource`/`@jsxRuntime` pragma (under any `jsx` mode), resolved every way the compiler might, when an import the compiler adds itself (the JSX runtime, `tslib` under `importHelpers`, a `@typescript/lib-*` replacement) resolves to it, when one of its `typeRoots` folders holds it, or when it sets a resolution option the action does not follow, such as `moduleSuffixes`, `rootDirs`, `customConditions` or `jsxImportSource`), unless any file reads modules out of the machinery's own properties (`require.cache[…].exports`, `module.parent.exports`, `module.children`, `const { cache } = require`). A `#name` handed to such a call refuses when it matches an `imports` key of the nearest `package.json`, and once any file writes the module search paths (`module.paths`, `NODE_PATH`), so does a bare name ending in the module's file name. Before, an `Object.assign` or a computed write through such a load that replaced the accessor with an async one went unseen, and the read was folded to a value the program does not produce.
- JavaScript and TypeScript: a `tsconfig.json` that `extends` a workspace package declared with bare `workspace:` (or any range after the colon, such as `workspace:>=1 <2`) is now read like one declared `workspace:*`, so the options it inherits (`paths`, `target`, …) are no longer treated as unknown.
- **Go:** a flag read on the right of `&&` in an `if` with no `else`, whose receiver or arguments call something (`if ok && client.BoolVariation("KEY", r.Context(), false) {`), is now removed instead of refused. The `if` is split in two, so the call still runs only when what was on its left holds: `if ok {` keeps `_ = r.Context()` ahead of the body.
- **Go:** a call of a function or method of your own repository whose body only reads (`return`, `if` and `switch` over a closed list of expressions that call nothing else and cannot panic, so a field is read through a pointer only after the function's first statement returns when it is nil) no longer counts as work a flag read's removal must keep, so `flags.ClientFor(cfg.Current().Name)` in a read's arguments folds with the read instead of refusing it or being kept as `_ = …`.
- **Go:** a receiver typed by a type parameter named like a type of its package (`func h[Config any](x Config)`) is no longer taken for that type, so neither a pure-call proof nor an in-memory flag store's setter is read through it.
- Go: a test that sets a flag in an in-memory flag store to both values no longer refuses the removal when the value that stays is `false`. The part of the test that ran with the removed value is cut, the write back to `false` goes with it, and the rest of the test is kept. The cut is made only when every statement in it is a call of the code under test or an assertion on what it returned; anything else refuses the flag. The call of the code under test must also be made outside the cut, as a statement of the test with the same arguments, where it runs whenever the cut does (before the cut, or after it with nothing between them that can end a passing run: a `return` or `t.Skip`, even inside an `if`, `switch`, `for` or `select`, a `t.Fatal` of its own, or a call handed `t` such as `t.Run` or a helper), and on names the test binds once and never reassigns, and a constant an assertion names must be one formatting cannot run code for (untyped, of a basic type, or of your own type over one with no `String`, `Error`, `Format` or `GoString` method).
- Ruby, PHP and Swift: a negated assertion the removal turned into one that can only
  fail (`expect(false).to_not eq(false)`, `$this->assertNotTrue(true)`,
  `XCTAssertNotEqual(true, true)`) was left in the pull request unreported. It is now
  treated like the other failing assertions.
- Ruby: an assertion the removal turned into one that can only fail was missed at the
  end of a line in a file with Windows (CRLF) line endings, or inside a one-line block
  (`it { expect(true).to be(false) }`), so the pull request kept a test that could only
  fail without saying so. Both are now judged like any other.
- ERB: a rewrite that leaves a tag ERB does not compile as written now refuses the
  file instead of passing the syntax check: Ruby that does not parse on its own (code
  split across two tags), code starting with `.` or `&.`, a statement tag holding only
  a value, an output tag holding `end`, `else` or another clause, or an output tag
  holding two statements (ERB prints only the last; a heredoc and its body
  are one), or a heredoc whose terminator does not have a line of its own
  inside the tag (`HTML %>`).
- Go: an import that a fold leaves unused is no longer deleted when deleting it may stop work: when the package it names, or a package of your repository that one imports, does work on load (an `init` function, a package-level `var` set by anything but literals, names and composites of them, or a blank or dot import of an outside package) that the file's package no longer loads through its other imports. It becomes a blank `import _ "path"` so the work still runs, and the pull request lists it. Files no build compiles (`//go:build ignore`, or a name starting with `_` or `.`) are not counted.
- Go: a dot import (`. "path"`) that a fold leaves unused no longer stays behind and breaks the build: it is deleted, or kept as a blank import by the same rule. A name counts as using the dot import only where it is read as an expression or a type and no declaration in scope (a method receiver's type parameter included) shadows it; never as a struct literal's field key (when the literal's type is a package-level struct type whose name nothing else in the package declares) or inside another package's type name (`dep.Thing`). Anywhere else, or when the tool cannot tell, it refuses the flag instead of writing code that might not compile.
- **C#:** a read of the flag through a key constant whose kept branch names the constant again (`if (!features.IsEnabled(FeatureFlagKeys.Migration)) { logger.LogInformation("{Flag} is off", FeatureFlagKeys.Migration); return; }`, removed with the flag off) is now folded. The constant's declaration and value stay for the mention the branch keeps, as they already did in Go, TypeScript and JavaScript; a `const` cannot be given another value, so the folded read says what the read did. This holds for a constant in the read's own file and for one declared in another. Only a kept mention whose value cannot come back into a flag read counts: a logger or thrown-exception argument (directly, through an interpolated string or `string.Format`), `nameof`, a `case` label, an attribute argument, or an argument of a library type's method (none your repository declares or implements, none in your accessors' or an SDK's namespace, not a delegate, extension or collection) whose value goes nowhere but a condition, and only while no accessor call in your repository takes a key that could be a value handed to it (an SDK's reads count where your repository may bring the SDK's namespace into scope, and elsewhere unless the call's receiver is proven to be a .NET, Azure SDK, test-library or repository type and your repository declares no extension method of that name, unless that extension is proven to read no flag). A method of your repository is never followed. Any other kept mention leaves the file whole. Before, the read was left and nothing was rewritten.
- **C#:** a run that rewrites nothing while a read of the flag through a key constant is left unfolded (the constant is also named somewhere this run cannot prove is a read, outside a branch the fold removes or keeps, or its type is taken whole) is now refused, naming the read and each mention that kept it. So is a run that rewrites nothing while any accessor call in C# code, a Razor component or a view still takes the flag's key (a `@if (Features.IsEnabled(Keys.K))` in a view, a constant in another part of a partial class, a local, field or property bound to the key, a helper's parameter some call hands the key, an interpolated string with the key in it). Before, these were reported as if nothing matched, and in a run over several languages a pull request could be opened for the others while the C# read stood.
- **C#:** a key constant was deleted while a gitignored generated `.cs` file (a source generator's output, anything under `obj/`) still read it, so the build failed with CS0117. A gitignored `.cs` file that reads the constant now keeps its declaration, as any file the run doesn't rewrite does, and when that read is the only change left, the flag is refused naming it rather than reported as having no changes.
- **C#:** a test verifying that the flag accessor was called with any key (Moq `Verify(f => f.IsEnabled(It.IsAny<string>()), …)` or `It.Is<string>(…)`, NSubstitute `Received(…).IsEnabled(Arg.Any<string>())`, `Arg.Is<string>(…)` or `ReceivedWithAnyArgs(…)`, FakeItEasy `A.CallTo(() => f.IsEnabled(A<string>._)).MustHaveHappened…()`, `A<string>.Ignored`, `A<string>.That…` or `.WithAnyArguments()`) was kept while the removal deleted the call it counted, leaving a test that fails. It is now deleted when no other call of the accessor is left in the repository, and the flag is refused, naming the verification and the call left, when one is. A verification is deleted only when it stands on its own directly in the body of a test method that carries no attribute but `[Fact]`, `[Theory]`, `[Test]`, `[TestCase]`, `[TestMethod]`, `[DataTestMethod]`, `[InlineData]` or `[DataRow]` (none of them redeclared or aliased), is not `override`, `virtual`, `abstract`, `new` or `partial`, sits in a class that is not `partial` nor derived from one of the repository's classes, is named nowhere else in the repository, and belongs to a test project none of whose files mentions a verification failure (`ReceivedCallsException`, `MockException`, `ExpectationException`, or an alias of one) or an API that expects code to throw (`Assert.Throws…`, `Assert.Catch…`, `Throws.…`, `Record.Exception`, `Should().Throw…`). Anywhere else the test may expect it to fail, and it refuses the flag. Verifications that only bound the count from above (`Times.Never()`, `DidNotReceive()`, `MustNotHaveHappened()`) stay.
- **C#:** other counts of the accessor's calls with any key now refuse the flag when the removal deletes one: a call inside NSubstitute `Received.InOrder(…)`, an answer that runs code (Moq `Callback(…)`, NSubstitute `When(…).Do(…)`, `AndDoes(…)` or a lambda answer, FakeItEasy `Invokes(…)` or `ReturnsLazily(…)`), any other answer for any key, a Moq setup's included, that is not one value written in the same statement (a literal, or a parameter or local declared `bool`; not a method group, a computed value, or a configured call stored and chained on later), and a Moq setup for any key that a `VerifyAll()`, `Verifiable()` with `Verify()`, a `MockRepository` or an undeclared base class may check.
- **C#:** an any-key verification is no longer deleted when evaluating it runs the test's code (a matcher that records the keys it saw, such as `Arg.Is<string>(k => seen.Add(k))`, or a count computed by a call, such as `Received(Next())`): the flag is refused instead. A count of every call a test double received (NSubstitute `ReceivedCalls()`, Moq `Invocations`, FakeItEasy `Fake.GetCalls(…)`) now refuses the flag too when the removal deletes a call of the accessor, unless the count only looks at calls of other names (`Any`, `Count`, `First`, `Single`, `Last` or `Where` filtered on `GetMethodInfo().Name` or `Method.Name`), or that double can never be the accessor's: it is followed to the call that made it, a .NET or test library type never is, and another package's type is only when the test project's `packages.lock.json` shows its package depending on the accessor's. That lock file counts only when restore is locked (`RestoreLockedMode`, or a CI workflow restoring with `--locked-mode`) and names the accessor's package, or the repository declares it as an MSBuild SDK. `using` aliases are read as what they stand for, a field is followed to its initializer only when nothing else can write it (no assignment; no `Unsafe` reference, `[UnsafeAccessor]` or reflection lookup that may reach it), and a double followed only by its declared type keeps the count unless that type is the repository's and no type or double of the repository may be both it and the accessor's.
- **C#:** a test file whose only calls of your accessor with the flag's key are NSubstitute stub setups (`features.IsEnabled("new-checkout").Returns(true);`, or `.ReturnsForAnyArgs(…)`) is no longer refused because a no-op implementation of the feature service (one that ignores the key) is reachable from its test project, for example a seeding tool an integration-test project references. A stub setup configures a test double and reads no flag, so no implementation answers it; the stub itself is still removed with its test, or the flag refused, exactly as before. Any other call of the accessor with the key in that file (a real read, a call wrapped in parentheses, a key handed to `Returns` itself) is judged as before, and so is every stub setup in a file that does not import `NSubstitute` with a plain `using`, in a repository that declares an extension named `Returns` or `ReturnsForAnyArgs` (an extension method, `ref`/`in` receivers included, or any member of a C# 14 `extension(…)` block) or has a C# file naming one that does not parse, or where your repository declares the accessor returning anything but a boolean.
- **C#:** a test double's stub of the value the flag keeps is no longer deleted while a read of the key is left anywhere in the repository (a C# file, a Razor component or a `.cshtml` view), such as an attribute that is not one of your `accessors` (`[RequireFeature("new-checkout")]`), a view that injects the feature service, or the key's constant passed elsewhere. Without its stub the double answered its default, so a test reaching that read would have failed. The stub now stays, answering the value the flag keeps with the key spelled as a string (`.Returns(flagEnabled)` in a helper whose parameter the removal takes out becomes `.Returns(true)`), and the pull request lists it; a stub that cannot be rewritten to one `true`/`false` answer refuses the flag, naming the read left. A Moq setup beside such a read is never kept: the flag is refused, since a setup the test no longer reaches fails `VerifyAll()`, and whatever the mock's object is handed to may verify it.
- **C#:** a no-op implementation of your feature-service interface (`public bool IsEnabled(string key, bool defaultValue = false) => defaultValue;`) in a separate project that the reading project never references, directly or through `<ProjectReference>`, no longer refuses the flag. A seeding tool or CLI that references your app to borrow its services, and registers its own no-op, is another program: nothing the reading project is built into can register or construct it, so the read is judged as if it were not there. The no-op still refuses the flag when the reading project references its project (so it may register or construct it there), when a project referencing a test project's reads does, when the no-op's class lists a type of your own repository (or is `partial`) and nothing else reads the key, when a remaining implementation fails the key check, when the calling file is a file-based app (`#:project`), when it may be loaded at run time (a project reaching it references without copying, `Private="false"` or `ExcludeAssets` runtime/all, or the reading program loads assemblies or types by path or name, `LoadFromAssemblyPath`, `Assembly.LoadFrom`/`LoadFile`/`Load`, `Type.GetType(name)`, Scrutor's `FromApplicationDependencies`/`FromAssemblies`), or when the project graph cannot be read whole.
- **C#:** F# and VB projects are part of the project graph, so a test project referenced by one is judged with what that project references. A linked `<Compile Include>` written in a different case from the file names the file it matches ignoring case, as Windows and macOS build it, instead of a file that does not exist.
- **C#:** a `Directory.Build.props` that chains to the one above it with `$([MSBuild]::GetPathOfFileAbove('Directory.Build.props', '$(MSBuildThisFileDirectory)../'))` is now followed when the starting directory is absolute (a relative one depends on where the build runs and still makes the graph unreadable). It used to make the whole project graph unreadable, so every declaration was judged for every call, as if any project could load any other.
- **Dart:** an enum entry that is merely named like the flag key (`enum CameraSurface { none, scanner, ar }` while removing the flag `ar`) is no longer reported as an entry holding the key whose reads were left, when every read in the repository passes its key as a plain string literal. It is still listed when a read may be handed something else as its key (a variable, `.name`, the entry itself, or the accessor passed as a value), since the entry's name could then be the key.
- **Ruby:** a modifier statement (`return head(:forbidden) unless allowed?`, `audit rescue nil`) in the branch a fold keeps is no longer refused when the fold moves it out of the `if` into the method's body. Moving it from one statement list to another needs no parentheses. A modifier that loses the parentheses around it is still refused, and so is one in a branch of an `if` that is a value (`x = if … y if z end`), where the spliced statement would join the assignment.
- **Ruby:** the dead statements after a `return` that a fold wrote are now removed when a later one reads a local in a way that also parses as a method call (`[wait - 1, 0]`). Before, the removal stopped at that local's assignment and left the rest of the dead code standing. The statements now go from the end, so every read goes before the assignment it reads.
- **Swift:** a declaration in the kept branch of an `if` is now moved out of the `if` when the same name appears elsewhere in the function only as a call's argument label (`start(runner: r)`), a parameter's external label (`func f(runner r: R)`) or a member (`job.runner`). None of these names a local. Before, the `if true {` stayed.
- **Go:** an `if` with an initializer that becomes unreachable behind a `select` or a type switch the fold left terminating is no longer counted as a lost side effect. It never ran, so the run no longer refuses the file for it.
- **Go:** when a fold splices a kept block into its parent, a label on that block, a comment trailing its last statement and the tail of a `select` or `switch` it ends are now kept right. A label inside a closure is no longer mistaken for a label of the enclosing function. Code after a `select` that the fold left terminating is removed with the rest of the dead tail. Before, some of these folds were refused and others dropped the comment.
- **ERB:** a fold inside a multi-line output tag (`<%= … %>` spread over several lines) is now mapped back to the template. Before, the template was withheld.
- **Go:** an accessor that reads your own flag registry no longer folds a flag that production code sets in the registry's store through a package-level variable holding its key, or through a function returning one (`var name = "new-checkout"; featureflag.Set(org, name, true)`): such a flag is refused, naming the call. Before, the pin was missed and the flag folded to a value production did not answer.
- **Go:** a mockery or gomock expectation of a configured accessor (`m.EXPECT().IsEnabled(ctx, KEY).Return(…)`) no longer refuses the flag as a read the accessor check cannot prove: a call through a generated mock's `EXPECT()` recorder records a stub and reads nothing. Expectations are now recognised with the key where your accessor takes it (`IsEnabled[1]`) and with mockery's `Maybe()`, `Once()` and `Twice()`. A testify stub that names the accessor in a string (`m.On("IsEnabled", ctx, KEY).Return(false)`), which no fold reaches, is resolved the same way when the mock's type embeds testify's `mock.Mock` (directly or through embedded types of your own), so its test no longer goes red after the removal. A testify stub of the accessor the removal cannot decide (a `Run(…)` after it, one in a helper outside a test, two stubs of the key, the key inside a matcher) and an `AssertCalled`/`AssertNotCalled`/`AssertNumberOfCalls` of the accessor with the key now refuse the flag, naming the line, instead of leaving a test that fails; an `On` call on a value that is no testify mock is left alone.
- **Go:** a mock stub in a table-driven test that returns a field of the row (`.Return(tt.enabled)`) is resolved: the rows that set the field to the removed value are deleted as their own tests, the stub goes, and the now-unused field goes with it. Before, the flag was refused.
- **Kotlin:** a kept branch that declares a local is now unwrapped when a lambda inside it declares a name that also appears elsewhere in the function (`hook { val result = … }` beside another `hook { val result = … }`). Before, the leftover `if (true) { … }` made the flag refused. Only the names the branch itself declares are checked now: a local inside a nested lambda, local function, local class or nested block stays where it was, so it cannot clash with anything.
- **Java, C#:** the same kept branch is now unwrapped too, instead of keeping its braces as a bare block.
- **Kotlin:** a kept branch holding a local function written as `@Suppress("…") fun helper() = …` on one line is no longer unwrapped. The parser does not see that line as a declaration, so unwrapping it could make a later `helper()` call the local function instead of the one it meant; the flag is refused instead.
- **Python (django-waffle):** a test that pins the flag through a name instead of a literal no longer refuses the removal when the values it can pin are written in the test: `with override_flag("k", active=active)` inside `for active, status in ((True, 200), (False, 404)):`, `itertools.product(..., [True, False])`, a local list of rows, `not <name>`, or a parameter filled by `@pytest.mark.parametrize` or `@parameterized.expand` rows. A test whose rows can pin the removed value is deleted, as a test pinned to the removed value already was, except that only the rows passing the removed value are deleted from a `pytest.mark.parametrize` or `parameterized.expand` list when the pin is the test's only one; a test whose rows all pin the kept value loses the pin. A pin held as a value in a test (a row of contexts the test enters later) is read the same way. A name bound any other way, or rows that are not literals, still refuse the flag.
- **Python (django-waffle):** a module-level test helper that pins the removed value (for example a `@contextmanager` wrapping `override_switch("k", active=True)`) no longer refuses the removal when the only mentions of it anywhere in the repository are calls inside the tests of its own file: those tests are deleted, since each runs the removed branch, and the helper goes with them. That needs the helper to run the pin on every call: its `with` a direct statement of the body with nothing before it that can branch or return, and a context manager's only `yield` inside it. A helper called from anywhere else, handed on as a value, imported, or named in a string or a configuration file still refuses.
- **Python (django-waffle):** a test class pinned to the removed value that also holds a test pinning the kept value (`@override_switch("k", active=False)` on one method of an `@override_switch("k", active=True)` class) no longer refuses the removal when nothing else the class pin covers can reach the flag: the kept-value test stays, without its pin, and the class loses its pin and its other tests. That needs every base class of the class to be found, defined once and never patched afterwards (`Base.setUp = f`, `setattr`), and its `setUp`/`tearDown` to do nothing but call `super()` or assign literals, plain attributes, a `RequestFactory` or a test client; no inherited test and no override of the test runner's other methods; only Django's settings overrides and tags, unittest's skips, pytest marks or other flags' pins as decorators; and a kept test that registers no cleanup and calls no other test. Anything else still refuses.
- **TypeScript/JavaScript:** a test that runs fixed text with `new Function(code)` no longer refuses every flag whose read it can reach. When the code is a string literal, or the script an HTML page ships inline (`readFileSync` of a file in your repository, by a path built from the test's own location, then `html.match(/<script id="boot">([\s\S]*?)<\/script>/)[1]`), the text is read and judged like any other script: if it loads nothing, the call is no load. Code built any other way, text that loads a module, evaluates code again or does not parse, a regex with flags or anything but literal text around `([\s\S]*?)`, a match array written or handed on, a file outside the repository, and a test that mocks `fs` still refuse as before.
- **TypeScript/JavaScript:** a removal is now refused when any test of the repository (a `.ts`, `.tsx`, `.js` or other TypeScript-family file, changed by the run or not) still asserts that something was called with the flag key: `expect(sdk.isEnabled).toHaveBeenCalledWith('my-flag', …)`, `toHaveBeenNthCalledWith`, Sinon's `calledWith`/`calledWithMatch`/`calledOnceWithMatch`, or an `expect`, `expect.soft` or `assert` that reads `mock.calls`/`mock.lastCall`, directly or through a variable or destructuring. The key may be spelled as the literal or as a constant holding it. The fold takes that call away, so the assertion could only fail. A `.not` called-with matcher is not refused.
- **TypeScript/JavaScript:** a test file that mentions the flag key and mocks a module written with the `.js` extension a TypeScript ESM import uses (`vi.mock('./env.js')` for `env.ts`; `.mjs` for `.mts`, `.cjs` for `.cts`) is no longer refused as "a test double answers the flag accessor by flag key" when the module exists and neither it, a platform variant of it (`env.ios.ts`), nor any module it re-exports (`export … from`, `export *`, a re-exported import, a CommonJS `module.exports = require(…)`, followed through further re-exports) mentions the accessor. A re-export of a package or of a computed specifier, a module that cannot be found or read, and a directory with its own `package.json` still refuse.
- TypeScript and JavaScript: names that only spell a module loader or the global object no longer count as a load the tool cannot read, so a test that mocks a flag client's module is again judged only against the code its imports can reach. This covers a property, method, object key or method parameter named `require` (`options.require?.length`, `(rule.require ?? []).every(…)`, `this.require(id)` in a class declaring its own `require`), `typeof require` and `require.main === module`, an `eval` method of a value the file binds (`redis.eval(script)`), `new.target`, `import.meta.resolve`, `void vi`, a module mock factory's parameter named `importActual`, a `const` copy of the global object used only by named members (`const host = globalThis as …`), `const { setTimeout } = window`, `Reflect.get`/`set`/`has`/`deleteProperty` and `Object.getOwnPropertyDescriptor` on the global object by a key, `globalThis.fetch.bind(globalThis)` and `originalFetch.call(globalThis, …)`, `spyOn(window, …)` from a spy library, Node's `t.mock.method(globalThis, …)`, and a local function named like a global (`function frames() {}`).
- TypeScript and JavaScript: `(import.meta as any).glob(…)` is now read as a load of many modules, like `import.meta.glob(…)`.
- TypeScript and JavaScript: a package named in a Vite config's `optimizeDeps.include`/`exclude` or `ssr.noExternal` is no longer taken for one the config may redirect, so a test that mocks a flag client's module is judged only against the code its imports can reach.
- **TypeScript/JavaScript:** a test that imports from a package of your own workspace whose `exports` (or `main`) point at a build output that is not committed (`"./types": { "require": "./dist/types/index.cjs" }`) no longer counts as possibly loading every module of the repository. When a mock in that test would have refused a flag only because of it, the package's own files are followed instead (any of them may end up in its build), so a test that cannot reach the flag's read through them no longer blocks the removal. It still counts as loading anything when something else may give the name a meaning: a `paths` pattern that fits it, a Babel config, a test runner alias that cannot be read, or an `overrides`/`resolutions` entry linking it elsewhere.
- TypeScript and JavaScript: a `tsconfig.json` that extends a config from a workspace package of the repository (`"extends": "@acme/tsconfig/base.json"`, or a name the package's `exports` map, such as `"acme-configs/tsconfig"`) is now read through that package when the package manager surely links it: declared as `workspace:`, one package of the name, nothing overriding it or installing it as a copy. Its `paths`, `baseUrl` and other inherited options then resolve imports as the compiler does, so reads behind a `~/…` alias are found and a test that mocks a flag's module is judged only against the code its imports can reach. A shared config named any other way still leaves those options unknown, and the flags that depend on them refused.

## 2.25.0

### Added

- **Go:** a helper that is handed the SDK's method as a value and calls it with the key (`getFlag(ctx, c.ld.BoolVariationCtx, flag)`, then `get(ctx, flag.Key(), …)`) is followed to that method, resolved where the caller spells it. The value must be a method value or a function's name written directly, and the helper may only call it. A closure, a call's result, a variable holding a function, or a helper that reassigns or hands on the parameter is refused and named.
- **Go:** LaunchDarkly's `BoolVariationCtx` is a known typed read (the key second).
- **Go:** an early return of the read's own default before it, when the client it reads through is `nil` or not yet initialised (`if ld == nil { return flag.Fallback() }`, `if !ld.Initialized() { … }`), is accepted like the default on the read's error path. Known logging calls may come before that return. Any other early return is still refused.
- **Go:** the read's failure branch may log through a known logger (`if err != nil { log.Warn("…", zap.Error(err), zap.String("flag", key)) }`), the key included in a known logging field.
- **Go:** a `trusted-loggers` input (`FEATUREFLIP_TRUSTED_LOGGERS`) names logging entry points of your own that you declare harmless, as the import path of the package and its logging function (`github.com/acme/app/pkg/logger.L`). A call rooted at one through an import of exactly that path, aliased when the package is not in your repository (`logger.L().Warn(ctx, "…", zap.String("flag", key))`) counts as a logging call when a wrapper is judged, so a wrapper that logs through your own logger is no longer refused for that. What the logger is handed is still judged, and the claim is yours: if such a call can change what a flag read returns, the removal is wrong. Available in the GitHub Action, the CircleCI orb and the GitLab component.
- Python: a test that patches your accessor (`mock.patch("app.views.has", return_value=False)` as a decorator, a `with` or `mocker.patch`, `mock.patch.object`, `monkeypatch.setattr(..., lambda *a: False)`, or a patched mock given one answer in the test, `m.return_value = False` or a `side_effect` deciding by key) is resolved like a pin of the flag when the answers it gives every flag the test may read leave only this flag's branch in question: a test pinning the removed value goes, also when it reaches the read through a model's `save`, a task or a signal receiver and asserts on what the removed branch did, and a patch of the kept value goes with the mock argument it hands the test.

### Changed

- TypeScript and JavaScript: when a load the walk cannot read refuses a flag from a file whose own imports were not followed to the read (a setup file, a module only tests load, or any test file where every test shares one module registry), the refusal now says which of those it is, instead of claiming that the read is within reach.

### Fixed

- Check removals already merged from an earlier version for these rewrites, which this release no longer makes:
  - TypeScript and JavaScript: an un-awaited LaunchDarkly server SDK read (`boolVariation`), or an accessor declared to return a Promise only in an installed package's types, folded as a boolean; and a read returned from an `async` function as an operand of `&&`, `||` or `??` folded. In JavaScript the fold could delete the branch that always ran.
  - TypeScript and JavaScript: a read through a module folded although a package copier, a renamed or applied `Object.assign`, a `Proxy`, `eval`/`new Function` or a logical assignment could replace the accessor.
  - TypeScript: a `boolean | undefined` read through a typed receiver, a destructured member or a `const` declared with a function type folded where `undefined` and `false` behave differently (`?? x`, a comparison with `undefined`, passed on).
  - TypeScript and JavaScript: a read folded although a test's mock or spy of its client reached it through a setup file, a `__mocks__` file or a setup file named only in a shared base config; and a test of the deleted branch whose title described it without the flag's key was kept and failed.
  - Python: a test that patched the accessor to the removed value was left in place and failed.
  - Kotlin: an accessor with a default argument that runs code folded, dropping that code.
  - Go: a read handed an argument that runs code folded, dropping the call; a bare call matched a same-named function of another package while a package-level `var` of that name was what ran; and a wrapper that released a lock it had not taken folded.

- **Go:** an accessor that takes a typed flag handle (`func (c *Client) BoolFlag(ctx context.Context, flag BoolFlag) bool`) and reads the key back with `flag.Key()`, directly or in a helper it hands the handle to (an interface parameter included), folds again. It used to be refused as "reads a member of the key". The getter must return the handle's one `string` field unchanged, and nothing in the handle's package may write that field, take its address, convert another value to the handle's type, import `unsafe`, or build a handle whose key field is anything but a string literal or a proven constructor's key. The handle's default (`flag.Fallback()`, a getter of a `bool` or number field) is accepted beside the read and on the read's error path. Any other getter or method of the handle is still refused, and the refusal now names the method called.

- **Go:** a read whose call is handed, beside the key, an argument that runs code (`client.BoolVariation(key, c.contextFor(), false)`, at any call the key passes through) is no longer folded, since folding drops that call: it is refused, naming the argument, unless the call only builds a value (a conversion, `context.Background()`, LaunchDarkly's `ldcontext.New`), is one of your functions proven to do nothing else, or is named in `side-effect-free-calls`.
- **Go:** a bare call inside a wrapper is matched only against functions of the wrapper's own package (and `pkg.F` only against the package that import resolves to), so a same-named function elsewhere no longer stands in for a package-level `var F = func…`, which now refuses.
- **Go:** a wrapper that releases a lock it did not take, or takes one it already holds, is refused (folding the read would drop a panic or a deadlock).
- **Go:** a bare call of a name that any file of the package declares as a `var` (a build-constrained twin of a function included) is refused, and a call of a predeclared type's name is no conversion when the package declares a function of that name.
- **Go:** an SDK read handed a function value (a callback, a method value, an option of a function type), or a composite holding a value of one of your types with methods (`map[string]any{"account": c.user}`), is refused: the SDK may call it, or serialize or print the value.
- Kotlin: an accessor that logs the flag key through your own logger (`logi("Read $key: $enabled")`) is no longer refused when that logger is a top-level function you import by name, a member of one of your `object`s, uses `if` checks that run no code, or ends by calling a function value kept in a `private` property that is only ever given lambdas which themselves only log. Each such value is checked where it is set, including every caller of the function that sets it. A refusal of a logged key now names the call that could not be proven harmless and why.
- Kotlin: an enum entry passed whole to an accessor that picks one of several providers (`providers.filter { it.hasFeature(feature) }.sortedBy(Provider::priority).firstOrNull()?.isFeatureEnabled(feature) ?: feature.defaultValue`) now folds when every provider your repository declares reads the entry's key and every `hasFeature` is pure: it only compares the entry with entries of its own enum, or looks the key up in a store such as `SharedPreferences.contains`. Whichever provider answers reads the flag. A provider that transforms the key or has an effect, a predicate with an effect, a selector that forwards anything but the same entry, a provider type from a library, and a fallback that runs code still leave the read alone.
- Kotlin: a provider that reads `preferences.getBoolean(feature.key, feature.defaultValue)` on Android's `SharedPreferences` is no longer refused for the default, when `defaultValue` is a property the enum stores.
- Kotlin: a log line beside the read whose template holds only a Firebase Remote Config read of the same key (`Timber.d("value = ${remoteConfig.getString(feature.key)}")`) is no longer refused.
- Kotlin: `Log` and `Timber` calls are no longer refused inside a class whose supertypes are all your own Kotlin types, nor because another file that does not parse uses `Timber.d(…)`.
- Kotlin and Java: a read of a library store such as `SharedPreferences` is no longer refused because some file writes a class literal (`SomeWidget::class`) near a parameter of the store's type.
- Kotlin: an accessor with a default argument that runs code (`fun isFeatureEnabled(key: String, tick: Int = Counter.next())`) is now refused, whether it is handed the key or an enum entry: the default runs on every call that leaves it out, so the call is not just a read.
- TypeScript and JavaScript: an un-awaited `boolVariation` read through a LaunchDarkly server SDK client (`@launchdarkly/node-server-sdk`, the edge and serverless SDKs built on it, and `ldclient-node`), whose result is a Promise, is no longer folded as if it were a boolean. Such a read bound and returned used to become `return true`, changing the function's return type, and one used in a condition could delete the branch that always ran. The flag is now refused unless the read is awaited, returned whole from an `async` function, or made on a Featureflip client the tool can recognise. This holds when the LaunchDarkly SDK is a dependency of a package of your own repository the code depends on (`workspace:`, `file:`, `link:`), and through `npm:` aliases. The same applies to `variation` and the other LaunchDarkly server reads when they are listed in `accessors`.
- TypeScript and JavaScript: an accessor declared to return a Promise only in an installed package's type declarations (`node_modules`), directly, through a type alias, an overload or a union, is now treated as returning a Promise when the file can reach that package: through its own imports, the modules of the repository it imports (relative, `paths` aliases, workspace packages), or the package's own dependencies. A tested read of it (`if (client.isEnabled("key"))`, `!!`, bound and then tested) used to be folded, which in JavaScript deleted the branch that really ran; the flag is now refused unless the read is awaited or its client is proven synchronous.
- TypeScript and JavaScript: a read returned from an `async` function as an operand of `&&`, `||` or `??` is no longer folded when it may be a Promise: the operator returned the Promise itself, so the fold changed what the function resolved to.
- TypeScript and JavaScript: a test file that mocks or spies on the client a flag read goes through, and whose own imports never reach that read, no longer lets the read fold when a setup file your runner names can load the read (for example `beforeEach(() => import("./route"))`). The setup file runs in that test's module registry, after the test's mocks are in place, so the read would answer what the mock says. The flag is now refused, naming the mock. The same goes for a `__mocks__` file standing in for a module the test loads, whose own imports now count as the test's.
- TypeScript and JavaScript: when a Jest or Vitest config loads another file of your repository that names setup files (a shared base config, a workspace package's preset), every file is now checked as a possible setup file. Before, a setup file named only there was never looked at, so one that drove the flag's client could let the read fold.
- TypeScript and JavaScript: a computed write that cannot reach the module an accessor comes from no longer refuses its flags. A write such as `ref.current[id] = n` or `state.items[id] ??= x` onto a parameter, a ref or a state object refused every flag read through a hook imported by name (`useFlag("new-checkout")`) anywhere in the repository. The action now finds every place the accessor's module is a value (a `require` or `import()` of it, a namespace or default import, a `const` holding one) and counts such a write only when its target is one of them, or when one of them is used other than to read a member, write one by a fixed name or hold it in a `const`.
- TypeScript and JavaScript: a flag read through a module is no longer removed when other code may replace the accessor in ways that were not recognised: a copier from a package (`require("object-assign")(flags, impl)`, `deep-extend`), `Object.assign` under another name (`const { assign: put } = Object`) or through `Reflect.apply`, `.apply` or `.bind`, a write through `new Proxy(flags, …)`, any other call the module is handed to, a logical assignment (`flags[name] ??= fn`), or code run from a string (`eval`, `new Function`, `setTimeout("…")`). These could make the read return a Promise; the flag is now refused instead.
- JavaScript: an accessor whose JSDoc gives it a function type returning something other than a boolean (`/** @type {(flag: string) => string} */`, `@type {function(string): string}`) is now refused like one documented with `@returns {string}`, instead of having its string folded as if it were the flag's value.
- TypeScript and JavaScript: a test of the branch a removal deletes is now found by what it does, not only by a title naming the flag's key. A test that runs that branch (the flag left at a default the removal deletes, or pinned to it, directly or through a helper) and does exactly what a test of the kept branch beside it does, up to one Testing Library assertion made the other way, is deleted when its title says, in any words, that it is about the flag being off. A test that runs both branches in turn, separated by `unmount()` or `cleanup()`, loses only the part that ran the deleted branch when the two parts are such a pair and can be cut apart cleanly. Where a test looks like one of these but can't be proven so (its title says nothing about the flag, it differs from the kept-branch test in more than the flag, or its parts can't be separated), the flag is refused and the test named, instead of the test being left to fail.
- TypeScript and JavaScript: these tests, and those whose title names the flag in the deleted state, are also removed from a test file the run otherwise left unchanged (its overrides kept with the flag's registry entry), once the run has removed a read of the flag and no other file still mentions it.
- TypeScript and JavaScript: a `require` that Node's `createRequire` (imported or destructured from `module` or `node:module`, or taken off `require("node:module")`) makes from the file's own location (`createRequire(import.meta.url)`, `createRequire(__filename)`, or a `const` set to one of them, such as `typeof __filename === "string" ? __filename : import.meta.url`), and that is only called with a literal or asked to `resolve`, is now read like `require("…")` of that literal. Before, any mention of `createRequire` counted as a load that could reach every module, so one such call in a module that only tests load (a package's version lookup, say) refused every flag in the repository. What such a `require` loads is judged as a `require` would be: a client, package or `proxyquire` bound or driven through it, a helper module loaded through it (one that resets every mock included), a route module it loads by a specifier built from literals, a getter it destructures, and a CommonJS module re-exported through it, all count. `createRequire` called from another base (a `__filename` the file binds, imports or writes, as a global's member too), renamed, handed on, taken off a namespace import, declared in the file or imported from elsewhere, or whose `require` is called with a computed name, still counts as reaching every module.
- TypeScript and JavaScript: a module loaded by a `require` of a template or of a specifier built only from literals (`` require(`./support/off`) ``, `require("./support/" + "off")`) is now known to be loaded by that file. Before, a test helper loaded only that way was taken for an entry point, and a module mock it registers was not judged.
- TypeScript and JavaScript: a `__filename` brought in by a default or namespace import is no longer read as the file's own path when judging what `createRequire(__filename)` can load.
- **TypeScript:** a flag read through a function destructured from a typed hook (`const { hasFeatureFlag } = useInfos()`, then `if (hasFeatureFlag('k'))`) folds again. It used to be refused as "may be a Promise". The hook must be a TypeScript function of the repository, in the same file or imported from one by name, that is not `async` or generic and declares its return type (on itself, or as the function type its `const` is declared with) as an object type or interface whose member is a required function returning a primitive. A parameter destructured under its declared type (`({ hasFeatureFlag }: Props)`, or `const { hasFeatureFlag } = props` in the function with `props: Props`) is proven the same way. JavaScript files, declaration files, optional members and members typed with `any`, a Promise or an unconstrained type parameter still refuse, and so does a hook whose type-check is switched off (`@ts-nocheck`, `@ts-ignore`, `@ts-expect-error`) or that returns a value from a module that declares no types or from a context created as `any`.
- **TypeScript:** an accessor declared through a function-type alias of its own file (`type GetFeatureValue = <T extends boolean | number | string>(feature: Feature<T>) => T | undefined; export const useFeature: GetFeatureValue = …`) folds again instead of being refused as "could be async". The alias is read through, and a return type that is a type parameter counts only when its constraint (and default, if any) is primitive. An alias naming a Promise, one of another file, `any` and an unconstrained type parameter still refuse.
- **TypeScript:** a hook declared `boolean | undefined` whose value is the left operand of `||` (`entries.filter((e) => monitorsOn || e.kind !== 'monitor')`) folds, wherever the result goes: `undefined || x` and `false || x` are the same value. The right operand of `||`, and an `&&` whose result is not used as a condition, still refuse.
- **TypeScript:** a read whose declared return type is a boolean that admits `undefined` or `null` is held to the `boolean | undefined` hook rule (folded only where it is used for its truthiness) wherever that type is declared: a property or method signature (through a typed receiver or a destructuring), a `const` declared with a function type or an alias of one, and `T | undefined`. A read through a key constant is held to it too. Comparing such a value with `undefined`, `?? x`, `typeof` or passing it on used to fold into code that behaved differently while the flag loaded.
- Python: a patch of the accessor the removal cannot resolve now refuses the flag: one pinning the removed value while the test also reads other flags it gives no plain answer for, a test answering the mock again, an answer that cannot be read, a patch in a fixture or helper, a kept-value patch whose mock the test inspects, and `patch.multiple` or f-string targets pinning the removed value. It used to be left, and the test then ran the branch that was removed.

## 2.24.0

### Added

- C#: a stub whose key is wrapped in a matcher accepting only it (`It.Is<string>(k => k == "key")`, `Arg.Is("key")`, `A<string>.That.IsEqualTo("key")`, or the same with a key constant of another file) is resolved like one naming the key. A receiver typed through `GetRequiredService<T>()`, a type deriving from your accessor's type, or a field of a base test class in another file counts as a double of the accessor.
- C#: FakeItEasy stubs of the flag read, `A.CallTo(() => fake.IsEnabled(…)).Returns(true)`, and their `MustHaveHappened…()` checks are resolved like Moq and NSubstitute ones: the stub of the kept value goes, and a test pinning the removed value goes with it.
- C#: a `bool` parameter that every call now passes the same literal, because the removal folded the flag read passed to it, is removed. The literal replaces its reads (and the branch it chose against folds away), the parameter leaves every declaration and its argument every call, and its `<param>` doc tag goes. This covers a positional `record`'s property, a class's method parameter, and an interface method's parameter with every implementation and Moq `Setup`/`Verify`. A test that passed or read the other value is deleted. When anything else could pass or observe the value (model binding, serialization, reflection, `with`, a method group, `dynamic`, a public API), the parameter is kept and the pull request names it with the reason.
- C#: a method the removal left returning the same `true` or `false` whatever it is given (a static method of a static class, or a private method) is inlined: every call becomes the literal, the branch it chose against folds away, and the method goes, with its class and file when nothing else was left in them. A test that called it is deleted. When anything else could call it (a method group, `nameof`, reflection, a public API, an argument that does work), it is kept and the pull request names it with the reason.
- C#: an instance property or method the removal left returning one `true` or `false` (`public bool DefaultsActive => true;`) is inlined at every `recv.Member` use and deleted, when nothing outside the repository can reach it and every receiver is a local, a parameter, `this` or a field of the calling type. A public property also needs every value of its class to stay in your own code (never handed to a serializer, a response or a logger), and no client outside C# to spell its name. An `x is null && …` around such a use folds as C# reads it.
- C#: tested against .NET 11 and C# 15, building the cleaned project on `net11.0` with warnings as errors. A flag read beside a `union` declaration or inside a collection expression's `with(...)` arguments is removed. A file using the `closed` modifier, an indexer in an `extension` block, or a labeled `break` or `continue` cannot be parsed yet, so it is left untouched and listed as `unparseable` while the flag's other files are cleaned; when it is the only file reading the flag, the flag reports `[engine-error]` and nothing is written.
- C#: a key held in an enum member and read as `Flags.X.ToString()` is resolved like `nameof(Flags.X)`, when every member of the enum has a distinct value and none carries an attribute. Before, the read was left in place while the rest of the flag was removed.
- C#: a Moq setup that names the key through another file (`Setup(x => x.IsEnabledAsync(Flags.X.ToString()))`, `nameof(Flags.X)` or a key constant) is resolved like one naming the key itself: the setup of the kept value goes, and a test pinning the removed value goes with it.
- C#: a Moq setup ending in `.Verifiable()` is resolved like the same setup without it.
- C#: a key constant read through its owner's fully qualified name (`IsEnabled(Bit.Core.FeatureFlagKeys.X)`) is resolved when nothing nearer can bind the first part of the name. Before, the file's reads were left and the constant kept.
- C#: a private test helper that stubs the flag read with its own `bool` parameter (`.Returns(flagEnabled)`) is decided by its calls: the test whose call passes the value being removed goes, and so do the stub, the parameter and every call's argument.
- C#: a gate getter that holds the flag's value between calls (a private memo record written only from the read, refreshed through `Interlocked`/`Volatile`, a `TimeProvider` and the client's `IsInitialized`) is now a keyless wrapper: its callers are inlined and it is deleted, with its memo. When its class goes, the event subscription, `Dispose()` and handler that kept the memo go too, and so does a test that only builds the class and calls its members.
- C#: an ASP.NET Core filter, a middleware or a mediator pipeline behaviour the removal left doing nothing but calling the next step is deleted, with its registrations, the `[ServiceFilter]`/`[TypeFilter]` attributes applying it and the comments above them that name it. Any other use of it keeps it, and the pull request says why.
- C#: a private field the removal leaves unread, set from an explicit constructor's parameter (the usual `IFeatureManager` injection, `?? throw new ArgumentNullException(...)` and `ArgumentNullException.ThrowIfNull(...)` included), is removed with the statement storing it, the parameter and the argument every caller passes for it, when every caller can be proven. Otherwise the pull request names the field. A class that is `partial` only for a .NET source generator that reads no field, such as `[GeneratedRegex]`, qualifies too. When the parameter is null-checked, every caller must pass something that cannot be null (a `new` expression, a mock), so a test asserting the check still throws.
- Go: an accessor can name the index of its key, as in Python, TypeScript and JavaScript: `GetFlagEnabled[2]` reads `GetFlagEnabled(ctx, store, "my-flag")`, with the key as a literal, a constant in the same file or another file of the package, an imported constant, or through a function whose whole body returns such a read. A plain Go accessor is still read with its key first or second only, and a run now logs a warning naming each call that passes the key to one in a later slot, with the spelling that would read it.
- Kotlin and Java: a flag read that passes an enum entry whole to an accessor you named, such as `isFeatureEnabled(FeatureFlag.NEW_CHECKOUT)`, is now removed like a read of the key itself, and so are test stubs of it (MockK `every { … } returns`, `verify { … }`, Mockito `when(…).thenReturn(…)`). It applies when the entry passes the flag's key as its first constructor argument, or to a property named `key` or `flagName`, and your repository declares the accessor with the enum, or an interface the enum implements, as its first parameter, and every declaration of the accessor that can take the entry, test fakes included, uses it only to read its key or to hand it to your own functions that do the same. A Kotlin call is left alone when anything else in your repository, such as a function-typed property, is named like the accessor. The entry is kept. Before, every such read was reported as not a read and the flag was left unchanged.
- Python: `await sync_to_async(f)(request, "k")`, `await database_sync_to_async(f)(...)` and `await asyncio.to_thread(f, request, "k")` are read as the accessor `f`, with the key in its own slot, when the adapter is an unconditional top-level import from `asgiref.sync`, `channels.db` or `asyncio` and nothing else in the file binds the name, so async Django views and Channels consumers are cleaned up like synchronous code. The `await` goes with the read; an un-awaited call is left alone.
- Swift, Kotlin, TypeScript and JavaScript: a flag read through optional chaining and compared with a literal is now removed. `client?.isEnabled("key") == true` and `client?.isEnabled("key") ?? false` (Kotlin `?: false`, TypeScript `=== true`) become `client != nil` (`!= null`) when the flag is served true and `false` when served false; `!= true` and `?? true` fold the mirror way. Before, every such read was left alone, so a codebase that reads its flags this way removed none of them. The receiver must be a plain name, `self.name`/`this.name` or a chain of names, not a call or a computed property declared in the same file. In TypeScript and JavaScript the read folds only when the repository proves the accessor returns a `boolean` (the receiver parameter's type declares it, in the same module or a relative import), for `boolVariation` as for a configured accessor; otherwise the flag is refused, since a `Promise` would compare differently.
- `trusted-accessors` input (Python only, for now): name an accessor by its qualified name (`myapp.features.has`) to declare that it returns the flag's value for the key it is handed. A call that resolves to exactly that name through the calling file's imports is folded without judging the accessor's body, which helps when the accessor is a bound method exported as a module attribute (`has = default_manager.has`). Every other check still runs. It is your declaration, not a proof: a wrong one produces wrong removals.
- TypeScript/JavaScript: a flag registry read by a function's own parameter (`FLAGS[key]` inside `export function useFlag(key)`) now loses the removed flag's entry, its test overrides and its type members, when every call of that function in the repository passes a key the run can read: a string literal, a constant (in the same file, imported from a module no test mocks and no `moduleNameMapper` or alias redirects, or `vi.hoisted(() => 'literal')`), or the parameter of another function proven the same way, such as a `<FlagGate flag="…">` component that forwards its prop. The removed flag's own key is accepted only at the calls the run folds. Anything the run cannot see, from a key computed at run time to the function handed on as a value or exported with no caller in the repository, keeps the entry as before.

### Changed

- C#: a string that only spells an options class's configuration section (a constant naming something else, a test assertion) no longer keeps a setting the run removes, when every configuration value in the code that runs with the class is only read by keys the run can evaluate; any other use of one keeps the previous rule.
- C#: a configuration key handed to a private method's parameter is evaluated from every call, including a loop over a private static table of literal rows (`foreach (var price in Prices) Read(price.Key)`).
- C#: a section's name in an assertion (`Assert.Contains("Payments", tags)`, a FluentAssertions `Should()` chain, or a private test helper that only compares the value) no longer keeps the setting.
- A comment that was a paragraph of its own (a blank line or the start of its block above it) directly above statements the removal deleted whole is now deleted with them, instead of being listed for a hand edit. Doc comments, tool directives, and a comment that would end up above a declaration it may document are still kept and listed.
- C#: a doc reference (`<see cref="…"/>`, `<seealso cref="…"/>`, `<paramref name="…"/>`) to a type, member or parameter the run deletes is now deleted with the sentence holding it, instead of being rewritten to `<c>…</c>`. Another sentence of the doc comment stays; a doc comment left with nothing to say goes whole, and so does one whose tags the deletion would leave unbalanced. Only `///` lines are edited: a reference in any other comment keeps the code it names, and so does a doc comment that would go whole from a declaration visible outside its assembly in a project that generates documentation without suppressing CS1591.
- C#: a type enumeration (`GetTypes()`) whose filter first asks for an implemented generic interface (`t.GetInterfaces().Any(i => i.IsGenericType && i.GetGenericTypeDefinition() == typeof(IHandler<,>))`) no longer keeps a gate family's types, when their base lists show none of them implements it.
- C#: a kept test named for several gates (`EitherGateOff_…`, `BothGatesOff_…`, `AnyGateOff_…`) whose test now sets exactly one other gate's fake to the state its name gives is renamed for that gate (`PlanGateOff_…`) instead of being listed for a hand rename.
- C#: a JSON file outside `appsettings*.json` keeps a gate's options class only when it has the configuration section as an object key; a data file that merely contains the section's name as a value no longer does.
- C#: a sealed test host that builds a gate fake from a settable `bool` property of its own (`public bool Gate { get; set; } = true;` with `new FixedGate(Gate)`), which tests set to a literal through the host, no longer keeps the gate: the fake is built with the value the flag keeps, the tests that set the removed value are deleted, the other writes go, and so does the property.
- C#: a public static test helper of a sealed class that also has an instance constructor, or whose class a project file names only in an XML comment, is now pinned like any other shared helper.
- C#: a gate's test fake is still found and removed when another fake in the same file has the same member text.
- C#: a private test fake nested in another class is no longer kept by a bare word of its name in a file outside C# (a workflow's comment, say); only a spelling through its outer class (`Outer+FixedGate`) counts.
- C#: a kept test whose name ends a part with a clause about the kept gate state (`Process_NewPathWhileGateOn`, `…WithTheGateOn`) is renamed without the clause (`Process_NewPath`) instead of being listed for a hand rename.
- C#: a wrapper class that also implements `IDisposable` or `IAsyncDisposable` is no longer refused as overridable, since all they declare is `Dispose`/`DisposeAsync`.
- C#: a constructor parameter is now removed when the class is named only by ASP.NET Core's `[ServiceFilter(typeof(…))]`, or in a `typeof(…)` gathered behind a private get-only property that only reads attributes and names, and a private method's registered parameter is removed when a call passes it a double built by a private helper that only builds a `Mock<T>`.
- C#: a string a logging call formats (`logger.LogInformation("… enabled …")`, no `{…}` placeholder) no longer counts as a lookup of a member by name, and a key of another configuration section set in an in-memory configuration (`["Other:Enabled"] = "false"` in a dictionary passed to `AddInMemoryCollection`) no longer keeps a setting of the same name.
- C#: a test class the run left with no test, only fields, helpers or private nested types that supported its tests (no attribute anywhere in them), is now deleted like an empty one.
- C#: a JSON text in a string (`"{\"enabled\":true}"`) no longer keeps an options class's setting of that name, when nothing that can reference the options class reads JSON into it: no configuration source built from in-memory text, no deserializer into it, a type leading to it, `object`, `dynamic` or a type parameter, and no request-bound parameter of it.
- C#: a value of an options class made by a private helper and handed to another private helper of the same type, which wraps it with `Options.Create` into a constructor, no longer keeps a setting of the class that the run removes; nor does such a value held in a `var` local, made by a helper that takes parameters or returns the configured instance, or passed through Moq's `new Mock<T>(…)`, while every use only reads another setting or hands it on that way.
- C#: that generic-interface filter is now also judged for a gate family with a record (which implements the `IEquatable<T>` the compiler adds) or a type implementing `IDisposable` or `IAsyncDisposable`, instead of keeping its types.
- C#: when only one setting of an options class goes, a JSON file outside `appsettings*.json` that has the section as a key keeps it only when the removed key sits under that section (an OpenAPI schema property of the same name no longer does).
- C#: a section name spelled in an endpoint attribute (`[Tags("Webhooks")]`, `[Route(…)]`, `[Http…]`, `[Produces]`, `[Consumes]`, `[Endpoint…]`) no longer counts as a string reading that configuration section.
- C#: a private test double nested in one class no longer keeps a gate family's types when another class nests a private type of the same name. A protected, internal or public namesake, a `partial` outer class, or a `using static` or alias reaching the other class still keeps them.
- C#: a by-name reflection lookup (`GetProperty`, `GetField`, `GetMethod` and the like) whose name comes from deconstructing a local array of constant tuples (`foreach (var (path, method) in new[] { ("a", "b") })`) no longer makes every string in your repository count as a possible name of the member being removed: the tuples' constants are judged instead. The same holds for a lookup whose receiver comes from deconstructing a `Dictionary` of `(typeof(…), …)` tuples (`foreach (var (key, (type, name)) in lookups)`), including one held by a private field that only its class reads.
- C#: a private field of constants or types that a by-name lookup loops over is now proven more often. Only a file .NET can reach (source, project files, files under a project directory, and files a project embeds, copies or includes) can spell its name. In C# only a spelling that could become the name at run time counts: not a comment, another type's own member, or a string only an assertion or a dictionary, JSON or string comparison takes. A lookup whose binding flags are written without `Static` no longer counts against a static field. A lookup fed by another proven private field of constants takes that field's constants.
- C#: a gate's member is no longer kept by a read of another type's member of the same name through a variable a `foreach` deconstructs (`foreach (var (row, hash) in rows)`) or through an `out var` of a dictionary's `TryGetValue`, when the collection's element type or the dictionary's value type is known and is not one of the gate's types. A call by simple name to the class's own method now has the type that method is declared to return, so a `var` initialized by one (`var rows = await LoadAsync();`) is typed too. Reads whose source type is not known still keep the member (`receiver-unproven`). An `out var` that is the only variable of its name in the member now also counts as the same receiver when it is read with a member none of the gate's types declares. A call by simple name to the class's own `private` helper is typed in a class whose base class is outside the repository, too: such a base is assumed to declare no method of that name.
- C#: a type enumeration (`GetTypes()`) filtered first by namespace, `t.Namespace == "Ns"` or `t.Namespace.StartsWith("Ns.")` with a plain string that matches none of the deleted types' namespaces, no longer keeps a gate family's types.
- A type-checker directive over code the run rewrote (`// @ts-expect-error` or `// @ts-ignore` above the line, a Python `# type: ignore` or `# pyright: ignore` trailing it) is now listed under a warning of its own near the top of the pull request, instead of with the linter directives. The rewrite can remove the type error the directive silenced, leave it, or move it to another line, so the warning asks you to run the type checker on the branch. A trailing Python `# type: ignore` on a rewritten line was not listed at all before. The warning also lists a `@ts-expect-error` kept above nothing (deleting it would empty its block, and TypeScript fails on it until you decide), and a Python `# type: ignore` or TypeScript `@ts-expect-error` removed with a declaration whose value was inlined into its uses, where the type error may now appear. `/// @ts-expect-error` and `/** @ts-expect-error */` (and the same for `@ts-ignore`) are read like `// @ts-expect-error`. In a dry run these are logged as warnings.
- A `// @ts-expect-error` or `// @ts-ignore` removed with the statements below it is now listed under the type-checker warning instead of with the removed comments. Deleting code can change the types the code after it sees (a guard that assigned a variable narrowed it), so a type error may now appear there; run the type checker on the branch.
- A comment on code the removal changed that describes nothing but the removed branch is now deleted, instead of being listed for you to reword. `// Hidden while the flag is off.` above a line the fold rewrote, when the flag serves `true`, goes whole. Every sentence must describe the flag in the removed state as one plain clause, with no other condition, list, aside, negation, hedge or other flag in it, so a comment that also says something still true stays and is listed as before. Doc comments, plain comments directly above a declaration (how Go, Ruby, Python, Kotlin and Swift write doc comments), tool directives and comments above code that could read another flag are never deleted this way. The pull request lists each deleted comment with its line, and the note for the comments that stay says why they were kept. The tool still never rewrites a comment.
- Kotlin and Java: a wrapper your repository declares that hands its key, untouched, to a read on an SDK client reached through the SDK's documented singleton accessor now folds instead of refusing: `Firebase.remoteConfig` and `FirebaseRemoteConfig.getInstance()` (Firebase Remote Config), `LDClient.get()` (LaunchDarkly Android), `OpenFeatureAPI.getInstance().getClient()` and `OpenFeatureAPI.getClient()` (OpenFeature), `Statsig` (Statsig Android) and `ConfigCatClient.get(sdkKey)` (ConfigCat), or a Kotlin `val` or Java local initialised with one of them and never given another value. The accessor must be imported from the SDK, your repository must not declare or rebind its first name, and the method must be one of that SDK's value reads (`getBoolean`, `boolVariation`, `getBooleanValue`, `checkGate`, `getValue`, …); anything else on the chain still refuses.
- Kotlin and Java: a class literal (`Boolean.class`, `Boolean::class.java`) handed to a read beside the key no longer refuses the wrapper.
- Java and Kotlin: a JUnit 5 `@Nested` class whose own `@BeforeEach` stubs the value the flag no longer has is deleted whole, like a test that stubs that value, when nothing else in the repository names the class and no test inside it stubs the read itself. Before, the flag was refused.
- Ruby: long methods are processed much faster. A 760-line method whose removal leaves 250 unused locals takes seconds instead of about a minute. The output is the same.
- Swift: a ternary on a removed flag whose fold would change the expression's type is now left in place by the transform itself, and the run is refused with a reason that names the ternary ("a ternary on the flag was left standing, because keeping one branch alone would change the expression's type"). Before, the same flags were refused after the fold with a different message. Which flags fold does not change.
- Swift: a ternary whose last branch is followed by a trailing closure (`<read> ? xs.first : xs.last { $0 > 1 }`) now folds when the branch it keeps is that last one, to `xs.last { $0 > 1 }`. It is still refused when it would keep the other branch.
- Python: a top-level Django test class decorated with `@override_flag`, `@override_switch` or `@override_sample` pinning the flag to the value it no longer has is deleted whole, like a test that pins that value. Before, the flag was refused. The class is kept, and the flag still refused, when anything else in the repository names the class (a subclass inherits the pin; a test selection, a CI job or a Dockerfile may run it), when a test in it pins the kept value or a value the run cannot read, or when it holds its file's only tests and another file names that test module.
- TypeScript and JavaScript: a load whose result is discarded, destructured into other names or read by another name (`(await import(file)).version`) no longer keeps an exported flag table, whatever it loads; nor does `require.resolve`, `import(file, { with: … })`, a `createRequire` require of a package by name, or a path built from the file's own directory that names another package's build.
- TypeScript and JavaScript: a string or comment that only spells `import(name)` or `import.meta.glob` no longer counts as a load when deciding whether a test file's mocks can reach a flag's read; a file that does not parse is still read by its text.
- TypeScript and JavaScript: ignored files (a tool's cache such as `.mypy_cache/`, build output) are no longer read as configuration that may alias a package, so they no longer turn off per-file test scoping.
- Kotlin and Java: an enum entry handed whole to a wrapper that combines the key's read with anything else (`forced || remote.getBoolean(flag.key)`) is no longer folded; the read must be what the wrapper returns.
- Go, Python, C#, Kotlin and Java: a repository declaration of a wrapper that never mentions its key and only returns `false`, a null or another of its parameters (`IsEnabled(key, defaultValue) => defaultValue`, `return false`) is a no-op provider, such as a seed tool's or an offline client's, and no longer makes every call of the wrapper refuse when another declaration reads the key. With no such reader beside it, the call still refuses, unless the call's receiver is declared as a type the repository does not declare (an SDK interface) that every no-op implements, whose own implementation then counts as the read.
- Java, Kotlin, C# and Go: a wrapper must declare a boolean return type, or its calls refuse: folded to a literal, a read of a string or a number would become a boolean its callers compare. A read whose method names the flag's opposite (`isOff`, `isDisabled`), handed only the key, refuses, and so does a call whose value nothing reads but that may write what the read returns (a `put` on a field, a function of yours that writes beyond its locals).
- Java, Kotlin, Go, Python and C#: a wrapper's body must now be a run of allowed statements followed by one `return` of the read: a known logging or printing call whose arguments are literals, the key, plain-typed parameters or locals; a lock or unlock (Go); a local bound to such a value, or once to the read itself; or a call of a pure function of the wrapper's own class or package. Anything else beside the read refuses (an assignment, an `if` or early `return`, a call bound or tested, `cache.clear()`, `store.disable(key)`, a logger field no known factory made), since it may change what the read returns. A read whose name has `off`, `disabled` or `not` as a word (`isOff(key, ctx)`, `isFeatureDisabled`, `isNotEnabled`) refuses whatever it is handed.
- Kotlin: a plain constructor parameter is no longer taken for what a member function reads, a `var` map built by `mutableMapOf()` no longer counts as a standard map when a class of yours extends a map, and a returned `val` read through a `$name` template outside a log line refuses. A type parameter named like an SDK type is not the SDK's (Java and Kotlin), and a typed SDK read handed a lambda refuses.
- Go: a call on a value declared as a type from outside your repository refuses unless that type is a known SDK's.
- Kotlin: a wrapper with no written return type is accepted again when its expression body is plainly Boolean (`= cache[key] ?: false`, a comparison, a known SDK's typed boolean read).
- Kotlin: an index read in a wrapper must be of a name (or `this.name`) bound to a standard map, and an inferred `?: false` body must fall back from a proven Boolean read; every OpenFeature read, direct or through a wrapper, folds only when your repository uses OpenFeature for nothing but getting a client, reading, building a context and registering a known vendor's provider; any other use (a hook, a custom, environment or in-memory provider, another API call) refuses it, in every language.
- Swift: more ternaries on a removed flag fold instead of being refused. A literal kept beside a name declared in the same file with the literal's own type now folds when the ternary is the whole value of a `let` or `var` without a type (`let mode = <read> ? "fast" : fallback` with `fallback: String`, `let n = <read> ? 0 : count` with `count: Int`), and so does an optional name kept beside `nil` (`<read> ? title : nil` with `title: String?`) and an array or dictionary kept beside an empty one (`<read> ? [item] : []`). The name must be a parameter, a local, or a property of the enclosing type that nothing else in scope could shadow; anything less certain is still refused.
- TypeScript and JavaScript: a `for (const isOn in …)` loop key, which is always a string, no longer refuses an un-awaited read through a receiver (`client.isOn(…)`) when the key is passed on, as in `install({ isOn })`.
- TypeScript and JavaScript: a variable at the top of a module (`const { isOn } = settings()`) no longer refuses an un-awaited read through a receiver, when nothing exports it, no shorthand `{ isOn }` appears in its file, and its file stores nothing under a computed key. A file whose only module syntax is type-only or its extension (`.mjs`, `.mts`), or that an HTML `<script src>` loads under the same name, is treated as a classic script, where the variable is a global and still counts.
- TypeScript and JavaScript: that check now reads vite and vitest configs that use `@tailwindcss/vite`, `vite-plugin-svgr`, `@storybook/addon-vitest`'s `storybookTest`, Nx's `nxViteTsPaths`, SvelteKit's `sveltekit` (with `$lib` imports) or `@vitejs/plugin-legacy`, that import `dotenv/config`, call `loadEnv`, spread `configDefaults` into the test list, define `import.meta.vitest` as `undefined`, set `onConsoleLog`, `resolve.extensions` or a browser-mode project, jest configs built with ts-jest's `createDefaultPreset` or `createDefaultEsmPreset`, a `jest-svg-transformer` transform, and a `jest.config.js` `moduleNameMapper` such as `"\\.(css|less)$": "identity-obj-proxy"`, so those setups no longer refuse.
- TypeScript/JavaScript: fewer flag registries are kept for reasons that cannot reach them: a `keyof typeof FLAGS` type, a comment or a string naming the registry; an `@/` import under a Vite app's solution `tsconfig.json` or a runner alias; a package only a linter's or formatter's config loads (`eslint.config.js`); an npm `overrides` reference (`"$vite"`) to a registry version; an alias to a package's build output; a computed `import()`, an unresolvable name or a tooling file in a sibling package that does not depend on the registry's; another package's `package.json`; data, prose and other languages' files; a static analyser's config; a workflow's `require('net')`; and an Astro `<script … />` without a body.

### Fixed

- Check removals already merged from an earlier version for these rewrites, which this release no longer makes:
  - Java, Kotlin, Go, C# and TypeScript/JavaScript: a wrapper that returns a string, a number or another non-boolean value folded to `true`/`false`, such as `"blue".equals(true)` or `true === "blue"`.
  - A read named as a negation (`isOff`, `isDisabled`, `isFeatureDisabled`) folded to the served value instead of its opposite.
  - A wrapper whose body first wrote the state it then read (a cache `put`, `clear()`, an assignment or a logging helper that writes), folded as if it only read.
  - TypeScript/JavaScript: a condition read of a module export that another file replaces through a computed key or a copier (`Object.assign`, `extend`, `merge`, `_.set`), folded although the export was not the one it reads.
  - Kotlin: a typed Mockito stub left as `` Mockito.`when`<Boolean>(true) ``, which throws when the test runs.
  - Java and Kotlin: a setup stub of the removed value written with `eq("…")`, a constant from another file or an enum entry, left in place so the tests it prepares now run the other branch.
  - C#: a Moq setup naming the key through another file, or a stub whose key sat inside a matcher (`It.Is`, `Arg.Is`, `A<string>.That`), left in place; and a test that relied on a loose test double's default `false` when `true` was kept.

- C#: a stub of the flag read whose key is wrapped in an argument matcher that names it in a way the removal cannot read (a wider or negated predicate) refuses the flag. It used to be left, with its test running the removed branch.
- C#: a stub of the flag read under a condition, a loop or a lambda inside a test refuses the flag: on the other path the double answers its default. It used to be resolved as if it ran every time.
- C#: a FakeItEasy call specification of the flag read in a shape the removal cannot decide refuses the flag, naming the file and line. It used to be rewritten to `A.CallTo(() => true)`, which builds and then fails when the test runs.
- C#: an NSubstitute stub of the flag's read with a `true` or `false` literal inside a `[Theory]` (or another data-driven test) now decides that test as it does a `[Fact]`: the test goes when it pins the removed value, instead of the whole flag being refused as "used as an object". A stub of a configured accessor is resolved only on a receiver typed, in the test file, as a type the repository declares the accessor in or one such a type implements; any other is left and refuses.
- C#: a Moq setup that names the key through another file and pins the removed value where no single test can be deleted (in a constructor or helper) now refuses the flag, naming the file and line. Before, the removal went ahead and left tests that run the removed branch.
- C#: a flag read after an `is` pattern test and `&&` or `||` (`days is not null && <read>`, `x is null || <read>`, `x is SomeType && <read>`, `x is > 3 && <read>`) and a `?.` on the right of `&&` (`a && b?.c`) now fold as the compiler groups them, and a generic type after `is` (`x is A<B>(1)`) is read as a type, never as comparisons. The C# parser grouped the operator into the pattern, so with the flag served false `days is not null && <read>` became `days is not false`, which compiles for a `bool?` and changes what runs. A removal PR already merged from an earlier version may hold such a line: search it for `is false`, `is true`, `is not false` and `is not true`.
- C#: a rewrite that touches an expression the C# parser still groups differently from the compiler is refused instead of rewritten.
- C#: when the run folded a flag read inside a member it could not inline (a getter that caches the value, say), a Moq or NSubstitute line it could not settle stayed in the tests: a helper's `.Returns(on)`, a lambda, the removed value set up in a constructor, or an expression-bodied `Verify` helper. The pull request listed those lines as a caveat, but its tests then failed, because the read they stub no longer happens. The flag is now refused instead, naming the file and the line. A stub of the kept value and a verification that the read never happens (`Times.Never`, `DidNotReceive()`) still count only as mentions.
- C#: a stub of the kept value still counts as live when the test may verify it (`.Verifiable()`, or anywhere in your C# code a `VerifyAll(`, the static `Mock.Verify(`, a bare `.Verify()` or a `MockRepository`), and a verification only counts as "never" when its times argument itself is `Times.Never`.
- C#: when the removal keeps the `true` branch, a test whose loose test double (NSubstitute, a default Moq mock, FakeItEasy, or a `SutProvider`'s auto-substitute) never stubs the flag, and so ran the `false` branch by default, is deleted only when it is sure to fail: it asserts that a member whose result the flag decides from literals returns the removed branch's value. Every other such test is kept and listed in the pull request, for your CI to decide. Before, they were left without a word.
- C#: a gate interface's test fake declared as a private class nested in a test class, with a common name such as `On`, made every file that spelled that word anywhere (an enum value `Toggle.On`, say) count as code that might hold a value of the gate. That kept the gate's callers in those files and left the wrapper inlined nowhere. Such a fake can only be named inside the class that declares it, so when every type of that name in the repository is such a fake, its name now counts only in the files declaring them. A public type of the same name, a fake nested in a `partial` class, or a file that does not parse and may declare the name still keeps it counting everywhere.
- C#: a method whose only `this` was a word inside a string or a comment (`"not allowed in this region"`) was judged as if it read the gate through `this`, which kept the gate's callers in that method. A `this` or `base` now counts only as code.
- C#: a JSON or other data file that a project embeds, copies or holds under its directory, spelling a private field's name, now keeps that field unproven: a by-name API may read the name from it.
- C#: a file that enumerates a type's declared members through `TypeInfo` (`GetTypeInfo().DeclaredProperties.Single(p => p.Name == "…")`, `GetDeclaredProperty("…")`) now counts its strings as possible member names, as a file calling `GetProperties()` already did.
- The pull request no longer warns about a test line that verifies a read happens never (`Times.Never`, `never()`, `times(0)`, `DidNotReceive()`, `exactly = 0`, `verifyNever`, `.not.toHaveBeenCalled()`) with a wildcard key. Removing a read cannot make that line fail, so the warning was noise on every removal of a repository that has such a test. A wildcard stub or a positive verification is still listed.
- Files that still handle a removed refusal message and sit outside the swept directories are now listed in their own note, marked as not examined, instead of being counted with the files the run did sweep.
- A next-line tool directive (`// eslint-disable-next-line`, `# pylint: disable-next=`, `//nolint` and the rest) on the first line of a file that starts with a UTF-8 byte order mark is now handled like one on any other line: deleted with the statement it applied to, or listed in the pull request when the code under it changed. It used to be neither. The byte order mark stays at the start of the file.
- A TypeScript `// @ts-expect-error` or `// @ts-ignore` separated from the line it covers by blank lines or `//` comments is now handled the way TypeScript reads it. Above a declaration the run inlined, it is removed with the declaration and listed under the type-checker warning; above a statement the run deleted, it is removed; above a line the run rewrote, it is kept and listed. It used to stay above whatever came next, unlisted, and TypeScript failed on it (TS2578).
- A Python `# type: ignore` trailing any line of a declaration spread over several lines (the first, the last or one between), whose value the run inlined into its uses, is now listed under the type-checker warning as removed with the declaration. Only one on a one-line declaration was listed before.
- Go: a flag read bound to a local (`enabled, _ := client.BoolVariation(…)`, then `return enabled`) is no longer refused because a different function in the same file declares a local of the same name; only the function the run rewrites is checked, and a refusal names a line in that function.
- Go: a flag read bound to a local inside a function literal assigned to a package-level variable (`var handler = func() bool { … }`) is now checked like one in a function, so a same-named package variable read before the local is no longer rewritten to the flag's value; such a file is refused.
- A tool directive for the line below it (Go's `//nolint` and `//lint:ignore`, `// eslint-disable-next-line`, `// @ts-expect-error`, `// @ts-ignore`, `# pylint: disable-next=` and similar exact forms) is deleted when the run deletes the statements below it outright and leaves nothing of its own in their place, instead of being left behind for an unused-suppression linter to fail on. A directive above code the run only rewrote, or moved above other code when the code around it was rewritten, is kept and listed in the pull request, and one kept only because deleting it would empty its block is listed as such, and a directive is no longer listed as a comment describing a flag's state.
- A comment above a statement the removal deletes is kept when it would be the only thing left in its block, so the removal no longer leaves an empty `if`, `else` or `catch` block that fails ESLint `no-empty` or staticcheck. The comment is listed in the pull request instead.
- Kotlin: inside your extension on an SDK client, a bare call that a star import of the file may bring in (`isNumeric(key)` under `import org.apache.commons.lang3.StringUtils.*`) is no longer taken for the client's own read; the wrapper refuses.
- Java and Kotlin: a test double of the flag read that the run cannot decide now refuses the flag when it names the key anywhere (`eq("…")`, a matcher lambda such as `argThat { it == "…" }`, a `thenAnswer`, a constant of another file or an enum entry), or when it stubs the read through any-argument matchers (`anyString()`, `any()`) with a literal answer, which pins every key. A setup method stubbing the value the flag no longer has used to be left in place while the code it stubs was rewritten, so the tests it set up ran the other branch.
- Kotlin: a read of another file's key constant through its owner (`Flags.SYNC`, with `import app.util.Flags`) is now removed when the file also has a star import of another package, such as `import androidx.work.*`. An import by name wins over every star import, so such a read can only mean that constant. The read is still left alone, and reported, when the star import names a package or class of your repository that declares something with the owner's name, and when the owner is reached through the file's package rather than imported.
- Java and Kotlin: a Mockito stub written with explicit type arguments (`Mockito.<Boolean>when(…)`, `` Mockito.`when`<Boolean>(…) ``, `whenever<Boolean>(…)`, `BDDMockito.given<Boolean>(…)`) is now decided like the plain stub: it goes with the kept value, and its test goes, or the flag is refused, for the removed one. Kotlin used to rewrite it to `` `when`<Boolean>(true) ``, which Mockito rejects when the test runs.
- Java and Kotlin: a stub holding a comment or a trailing comma (`whenever(<read>,)`, `when(/* flag */ <read>)`), or following `lenient()`, is decided like any other stub. One the run cannot decide refuses the flag instead of being rewritten to stub a literal.
- Kotlin: a `` doReturn(…).`when`(mock).<read>(…) `` or `doReturn(…).whenever(mock).<read>(…)` stub is recognised. One the run cannot decide, such as a setup method's stub of the value the flag no longer has, now refuses the flag instead of being deleted with the read.
- Kotlin: mockito-kotlin's `on { <read> } doReturn …` inside `mock { }` or `stub { }` is decided like any other stub, instead of being rewritten to `on { false }`.
- Java and Kotlin: a stubber-form stub of a keyless wrapper (`doReturn(true).when(toggles).isOn()`) is decided like `when(toggles.isOn())`. A stub of a wrapper the run cannot decide (`thenAnswer`, `doThrow`) now keeps the wrapper's callers, so the test can still drive them, where before the callers were rewritten and the test went red.
- Negated accessors (`!isDisabled`): a read whose key is held in a constant now folds to the opposite literal and the constant goes, as it does for an ordinary accessor. A constant of the read's own file was left whole in C#, PHP, Ruby and Swift, and kept after the fold in Go and Dart; a constant of another file was left, with its read, in every language but TypeScript and JavaScript. A mention of the constant in a branch of the read's `if` is judged by the branch the opposite literal keeps.
- C#: a comparison with the flag's read on a `bool?` (`if (enabled == <read>)`) keeps its comparison (`enabled == true`) instead of becoming `if (enabled)`, which does not compile. The same holds for `!= true`, `== false` and `!= false`, and for a member, call or `?.` whose type the run cannot prove is `bool`.
- C#: a read stored in a local declared with another type than `bool` or `var` (`bool? enabled = <read>;`, `object boxed = <read>;`) keeps its declaration, initialised to the flag's value, instead of having the value written into each use (`true.HasValue` does not compile). Such a file was refused before.
- C#: a local function whose only call the cleanup removed is deleted in a `switch` section, in a lambda (a field or property initialiser's included) and in a lambda or block of top-level statements too, so the build no longer fails with CS8321 under `TreatWarningsAsErrors`. A local function, lambda parameter or type member of the same name declared elsewhere no longer keeps it, and a class member's cleanup no longer deletes an unused top-level local function of the same name. The pull request lists each local function deleted this way.
- Python: `bool(<read>)` becomes the bare `True` or `False` in a file that names `bool` in an annotation (`-> tuple[int, bool]`), instead of being left as `bool(True)`.
- TypeScript and JavaScript: `Boolean(<read>)` is left as `Boolean(true)` or `Boolean(false)` in a file where `Boolean` is not the built-in, such as one binding it as a destructuring default, a bare arrow parameter or an `import X = A.B` alias, instead of being folded to the literal.
- Go and PHP: the dead code after a `return` the cleanup made unconditional is removed up to a label some `goto` in the function names; a labelled loop or label nothing names goes with it. It was left in place before.
- Swift: a `defer` whose only statement the cleanup removed goes too, instead of being left as `defer { }`. A dead `else if` before an `else` no longer leaves the kept branch's statements a level out with a blank line before its brace, and a comment after a removed branch's `}` no longer leaves the kept body indented a level too deep.
- Ruby: an `if` or `unless` used as a value whose kept branch is a heredoc (`text = if <read>` then `<<~HTML`, or `puts(if <read> … end)`) now folds to the heredoc, body included; it was refused before. In an ERB template such a file is still refused.
- Ruby: a one-line block whose only statement the cleanup removed keeps one space inside its braces (`{ |i| }`, not `{ |i|  }`), and a kept `elsif` branch no longer leaves a trailing space after `else`.
- Ruby: an `if` used as a value whose two branches are heredocs with the same terminator (`<<~HTML` in both) now folds to the kept heredoc, body included. The file was refused before.
- ERB: an `if` in a multi-line `<% %>` tag whose kept branch is a heredoc, or assigns one, now folds when the `%>` closing the tag is on a line after the `end`. The file was refused before.
- Ruby and ERB: a removal that would drop the highest numbered parameter a block uses is refused. `pairs.map { <read> ? _1 : _2 }` became `pairs.map { _1 }` before, which takes each pair whole instead of its first element; `it` and `_1`..`_9` are all covered.
- TypeScript and JavaScript: `Boolean(<read>)` folds to the literal when `Boolean` is only the name of a parameter in a type (a function type, an interface method, a tuple label). It was left as `Boolean(true)` before.
- C#: a condition the cleanup simplified no longer keeps a doubled pair of parentheses. `if ((o is string) == <read>)` becomes `if (o is string)`, not `if ((o is string))`, and `!((o is string))` becomes `!(o is string)`.
- Swift: a comment between the kept branch's `}` and a removed `else` stays, on its own line after the kept statements, instead of being removed with the `else`. A kept branch that starts with a `#if` at column 0 no longer has its code indented a level too deep.
- Swift: a chain of ternaries without parentheses (`<read> ? "a" : beta ? "b" : "c"`, or the read in a later condition of the chain) now folds. Swift groups such a chain from the right, and the cleanup does too now. It used to leave the condition behind as `true ? "a" : …` or `false ? "a" : …`, with the flag key gone. That includes a chain ending in `nil` (`let t: Track? = <read> ? .video : p ? .audio : nil`).
- Swift: a ternary whose last branch is followed by a trailing closure (`<read> ? xs.first : xs.last { $0 > 1 }`) is refused, and the run exits 1 naming the file. The closure belongs to `xs.last`, but served true the removal moved it onto the kept branch (`xs.first { $0 > 1 }`), which calls a different method. Put that branch in parentheses (`(xs.last { $0 > 1 })`) and the ternary folds.
- Swift: a ternary whose two branches are the same keeps a condition that makes a call. `<read> && check() ? "a" : "a"` served true becomes `check() ? "a" : "a"`, so `check()` still runs. It used to become `"a"`.
- Swift: a generic type's initializer after `try` or `await` in a condition (`if let box = try? Box<Int>(value) {`) is read as Swift reads it, not as two comparisons, and so is any line that starts with a bracket after a dotted name.
- Check Swift removals already merged for a ternary that held a `nil` anywhere, including one passed as an argument (`show(<read> ? nil : x)`); a ternary followed by a trailing closure (`<read> ? a : b { … }`), where the closure may have moved to the other branch; and a ternary whose two branches were the same and whose condition made a call, where the call may be gone.
- Python: a flag read bound to a local in one arm of an `if`/`elif`/`else` chain or a `match`, while another arm binds the same name to something else, no longer refuses the flag. The read becomes `True` or `False` in place and the local and its readers stay.
- Python: a local the removal leaves unread whose value reads only names and attributes, joined by `and`, `or`, `not` or a comparison (`settings.DEVELOPMENT or settings.TESTING`) is kept and marked `# noqa: F841`, so ruff's default rules pass; the pull request lists each one.
- Python: an import inside a function that the removal leaves unused is marked `# noqa: F401` even when another function imports and uses the same name.
- Python: an async adapter read (`await sync_to_async(f)(request, "k")`, `await asyncio.to_thread(f, request, "k")`) is no longer folded in a file that names a reflective dunder as a string or bytes, or as part of a dotted name (`getattr(f, "__globals__")`, `operator.attrgetter("gi_frame.f_globals")`) or reaches a frame without importing `sys` (`os.sys._getframe()`, a generator's `gi_frame`, `traceback.walk_stack`): such a file can rebind the adapter without spelling its name, so the call is left as written.
- Python: a flag read bound in one arm of an `if`/`elif`/`else` chain no longer leaves dead code when the removal leaves another test in the function decided by a literal, such as an earlier `if any((ready, True)): return` or a later one before the readers, an earlier statement that always returns (an `if`/`else`, `try`/`finally`, `with`, `match` or loop `else:` that returns on every path), a decided test around a nested `def`, or a `.get(key, True)` or `getattr(obj, name, True)` whose default the removal wrote. The run refuses the file instead. A test that held its literal before the removal (`if options.get("x", False):`, `if check(user, strict=True):`) no longer refuses.
- A Python `# type: ignore` or `# pyright: ignore` on a line that a removal cut from a statement it kept (for example `x: str = (flag_read  # type: ignore[assignment]` followed by `or legacy())`, which becomes `x: str = legacy()` when the flag is served false) is now listed in the type-checker warning. Before, the directive went without a word, and mypy could then fail on what was left of the statement.
- TypeScript and JavaScript: an exported flag table, or a function that reads one by its key parameter, no longer loses an entry when a script in another package may load it by a computed or unreadable path (`` import(`../app/${name}`) ``, `createRequire(base)("../app/flags")`). Node resolves a relative path across package boundaries, so such a load is no longer assumed unable to reach the table because its package does not depend on the table's. Only a computed specifier that starts with a package name is still judged by package.
- TypeScript and JavaScript: an exported flag table keeps its entries when a module is read through a `function` `.then` callback (`arguments[0]`), through `.default` where the module may be CommonJS (`(await import(file)).default.flags[key]`, a default import or default re-export of a module that is not `.mts`/`.mjs` or in a `"type": "module"` package), or through a name or key written with an escape (`\u0066lags`) or as a string (`import { 'flags' as f }`).
- TypeScript and JavaScript: an exported flag table keeps its entries when a module object is exported (`export const m = require("./flags")`), held as a promise and read in a `.then` callback, or destructured by a computed key.
- TypeScript and JavaScript: a computed `vi.mock(…)` path in another package now counts as a possible mock of a key constant's module.
- TypeScript and JavaScript: a test that drives a client is no longer missed when its imports reach the read through `eval` or `Function`, `createRequire`, a `require` held in a variable, a computed `vi.importActual(…)`, a directory named like a JSON file, or a JSON import a runner alias sends to code.
- Java and Kotlin: an enum entry passed whole to your accessor is now read as the entry's key when the accessor hands another member of the entry, beside the key, to a known SDK's typed boolean read, such as the vendor default held on the entry (`ldClient.boolVariation(flag.key(), context, flag.defaultValue())`). Those reads used to be left in place. A member read anywhere else, or one that decides what is handed as the key, still leaves the read alone.
- Kotlin and Java: a wrapper your repository declares that reads another key than the one it is given (`remote.getBoolean("android_" + key)`, a string template, `key.lowercase()`, an extension of your own on the SDK client), decides by the key itself (`when (key)`, `switch (key)`, `key == "x"`, `key.equals("x")`, `StringUtils.startsWith(key, PREFIX)`, `TextUtils.isEmpty(key)`, a `Regex` or a set holding the key), or never returns a read of it (`Log.d("ff", key); return true`), no longer has its calls folded to the flag's served value. A file calling it with the flag's key, or a constant holding it, is refused before anything is written, and the refusal names the declaration and what it does with the key. A test fake answering by key refuses a flag only for the tests that call it.
- Kotlin and Java: an enum entry handed whole to a wrapper (`isFeatureEnabled(Flags.X)`) whose `flag.key` is not read untouched (`"android_" + flag.key`, `when (flag.key)`, a helper that compares it) is no longer folded.
- Go, Python and C#: a wrapper your repository declares that reads another key than the one it is given (`"go_" + key`, an f-string, an interpolated string), decides by the key itself (`switch key`, `key == "x"`, `key.startswith("x")`, `string.Equals(key, X)`), or never returns a read of it, no longer has its calls folded to the flag's served value. Nor does one bound to a value (`var IsEnabled = func…`, a lambda, a `Func` field), one under a Python decorator that may change its arguments, or one that reads through a function value, a map built on the spot or a class supplying its methods dynamically. A file calling it with the flag's key, or a constant holding it, is refused before anything is written, and the refusal names the declaration and what it does with the key.
- A test fake answering by key refuses a flag only for the tests that call it: a Go `_test.go` or `testdata/` file, or a type only tests can make a value of; a Python test file; a C# test project or a file with test attributes. A C# declaration is judged for a call only when some project loads both.
- Java, Kotlin, C#, Go and Python: a wrapper that hands its key to a known SDK's typed boolean read (LaunchDarkly, OpenFeature, Unleash, ConfigCat, Flagsmith, GrowthBook, Featureflip), on a client declared as the SDK's own type, no longer refuses because of the call's other arguments: `internalClient.boolVariation(feature, LDContext.fromUser(user), false)` reads the flag, since the SDK's signature types the context. In Python, a context the SDK's constructor builds counts beside the key.
- Kotlin: a wrapper that logs its key in a template (`logi("read $key")`) or returns the read through a `val` read nowhere else is no longer refused for it, nor one that indexes a map a standard factory builds (`mutableMapOf()`) where the repository declares a `get` operator of its own.
- Go: a call on a value (`a.flags.IsEnabled(...)`) is no longer judged against a package-level function of the same name elsewhere in the repository, nor a bare or package-qualified call against a method. When the repository declares the name only in the form the call cannot run, a call on a value refuses unless the value is declared as a known SDK type whose read of that name takes the key there.
- Swift: a ternary whose kept branch takes its type from the other branch is refused, and the run exits 1 naming the file. Swift joins a ternary's type from both branches, so served true, `let v = <read> ? 1 : 2.5` became `let v = 1`, an `Int` where the code had a `Double` (it compiles and prints `1` instead of `1.0`), and `(<read> ? nil : s)?.count` became `(nil)?.count`, which does not compile. The kept branch is such a branch when it is a literal, `nil`, an implicit member, a tuple, an array or dictionary literal or a closure. It still folds beside a literal of the same kind (`<read> ? 1 : 2`), as the value of a declaration with a type (`let v: Double = <read> ? 1 : rate`), on the right of `=`, in a `return` of a function with a declared type, and a kept `nil` when compared or beside `??`. A kept `nil` folds only into a declaration or `return` whose type is one optional of a standard type, an array or dictionary type, or a type declared in the same file (a name from another file may be a `typealias` of `Any`), never through an assignment (`d[key] = nil` removes the entry); a `typealias` of `Any` in the same file is not a type. A call kept with a trailing closure the grammar puts after the ternary (`<read> ? 2.5 : make { 1 }`) folds only where a type is declared. A kept name, call or member chain still folds anywhere except beside a dropped `nil`.
- Check Swift removals already merged for a ternary whose kept branch was a literal, tuple or closure next to a branch of a different type (`<read> ? 1 : 2.5`, `<read> ? 1 : rate`, `<read> ? (n, 1) : (n, 2.5)`), where the value's type may have changed, and for a kept `nil` anywhere that does not fix its type (an untyped `let`, an argument, a closure, a collection element, `_ =`), where the code may no longer compile.
- Python: a file that does not parse no longer refuses a flag when it never spells a call of the accessor (the name followed by `(`).
- Kotlin: a wrapper that reads its key from Android's `SharedPreferences.getBoolean(key, default)` (or `java.util.prefs.Preferences.getBoolean`) on a value whose type is only inferred, such as a private `featurePreferences()` returning libxposed's `getRemotePreferences("…")` through `?.`, `takeIf { … }` and `?: run { …; null }`, no longer refuses because your repository declares a `getBoolean` of its own elsewhere, when no class of yours can be a `SharedPreferences`.
- TypeScript: a function that returns an un-awaited read from a file whose only imports or exports are type-only (`import type`, `export type`, an import used only in types), whose only sign of being a module is its `.mjs`/`.mts` extension, or whose compiled file an HTML `<script src>` loads (`dist/a.js` for `src/a.ts`), is a global of a classic script once compiled. It no longer folds to a literal because its own file only tests it, since another script can call it.
- TypeScript and JavaScript: an export named with a string (`export { load as 'isOn' }`) now counts as a declaration of that name.
- TypeScript: a TypeScript import alias named like the accessor (`import isOn = Flags.load`, `export import isOn = …`) now counts as a declaration that may be async. A read it can reach was folded to a literal even when the aliased function returns a Promise.
- TypeScript and JavaScript: an un-awaited read through a name bound by destructuring or as a parameter is no longer folded when that name may hold an async function. Only the shorthand form (`const { isOn } = getClient()`) used to count; a renamed pair (`const { a: isOn } = …`), an array element (`const [isOn] = …`), a rest element, a nested pattern, a pattern with a default, a plain parameter (`function f(isOn) { if (isOn("key")) … }`), a `catch` binding and a `for (const isOn of …)` variable now count too, so the flag is refused rather than rewritten to a branch the code never took (a Promise is always truthy). A parameter whose whole annotation is a function type that returns a primitive (`isOn: (key: string) => boolean`), or a union of such types with `null` or `undefined`, still folds.
- TypeScript and JavaScript: a default that is an anonymous async function, such as `const [isOn = async () => false] = list` or `function setup(isOn = async () => false)`, takes the name `isOn`, so a registry keyed by function names can make it the `isOn` a `client.isOn("key")` read calls. It now counts as a declaration of `isOn`, as `async function isOn()` does, and any anonymous function, arrow or class default (async or not) makes the name it binds count as a declaration wherever it is declared.
- TypeScript and JavaScript: a declared type proves that a read returns no Promise only when the whole annotation is a function type returning a primitive, or a union of such types with `null` or `undefined`. A union that also holds a Promise-returning function type (`((k: string) => Promise<boolean>) | ((k: string) => boolean)`), a generic such as `Wrap<(k: string) => boolean>`, or an object type with a call signature was read from the first function type found in it, so a declaration, class field, interface member, receiver type or parameter declared that way could fold a read that returns a Promise. These now count as possibly async.
- TypeScript and JavaScript: a read is no longer refused as "may return a Promise" because of a declaration that cannot be what it calls. A variable declared inside another function, such as `const { isOn } = getSettings()`, no longer counts unless that function puts it in a `{ isOn }` object or it holds a function it names (`const isOn = async () => …`, whose name a registry can use as a key), both for a read through an object (`client.isOn("key")`) and for a call of a function imported from your repository, or declared in the reader's module, that is proven synchronous. An object property or class field holding a primitive (`{ isOn: true }`) and a member typed with one (`isOn: boolean`) no longer count at all.
- TypeScript and JavaScript: a receiver typed with an inline object type (`client: { isOn(k: string): boolean }`) is resolved like one typed with an interface, so its declared return type decides.
- Negated accessors (`!isDisabled`): a file holding the accessor's name no longer refuses the flag just because it spells `const`, `let`, `var`, `String` or another declaration keyword or type of the language, or casts a key constant to `const` or a type keyword (`K as const`, `K as string`). These were read as names holding the flag's key, so a `declare const sdk: { isDisabled(…): boolean }` declaration, or a fold that left `const c = "q"` beside another `isDisabled` read, refused the flag.
- TypeScript and JavaScript: more writes of a name like the accessor count as declarations of it: a destructuring assignment or `for … of` loop writing the name or a member of it (`[isOn] = [f]`, `({ isOn } = src)`, `[o.isOn] = [f]`), a JSX attribute (`<Child isOn={check} />`), `Reflect.set(o, "isOn", check)`, an entry `["isOn", check]`, a named function expression (`register(async function isOn() {})`), and a `boolean`-typed class field whose initializer is not a primitive.
- TypeScript: a hook declared `boolean | undefined` whose value is compared with `true` or `false` (`useFlag("k") === true`, `enabled !== false`), or whose bound value is listed in a React hook's dependency array, is now removed instead of refusing the flag. A comparison with `undefined` or `null`, `typeof`, `??` or an argument is still refused, and the refusal now names the line that blocked it.
- TypeScript: an unannotated hook that returns a call through a React context typed in the same file (`useContext(Ctx).isEnabled(key)` with `createContext<{ isEnabled: (k: string) => boolean } | undefined>(…)`) is now treated as synchronous (also `useContext(Ctx).isEnabled(key)` directly, through `!`, destructured as `const { isEnabled } = useContext(Ctx)`, or typed by a class of the file; an optional member stays refused), so its flags are removed instead of refused. When a read is still refused because a declaration could be async, the reason now says that declaring its return type (`: boolean`) unblocks it.
- TypeScript/JavaScript: a prop or argument the removal emptied (`<TestProvider flags={{}}>`) was kept in any repository whose Vite or Vitest config sets a path alias (`'@': resolve(__dirname, './src')`), or where a test spies on a console method by a computed name. The alias and mapper entries are now applied to the imports from the call to the function: an entry that maps them to the same file lets the literal go, as it would without the config, and one that sends them to a stub, or a config that resolves modules by code (an alias's `customResolver`, a plugin's `resolveId`), keeps it. A spy on a global object's member no longer counts as a spy on the function.
- TypeScript/JavaScript: a `vi.mock` of the function's module in a file no `tsconfig` project includes (a shared setup file under `tests/`) was not recognised, because its `@/…` specifier did not resolve. It is now resolved through the runner's alias, and a mock there keeps the argument.
- TypeScript and JavaScript: a flag value the removal folded into a React hook's dependency array written one element per line (`[\n  enabled,\n  items,\n]`) is now taken out with its line, as it already was from a one-line array, instead of being left as `true` (which `react-hooks/exhaustive-deps` reports).
- TypeScript/JavaScript: a module mock in one test file no longer refuses a flag over an alias or a module that cannot affect that test, in two more layouts:
  - In a monorepo, another package's Vite or Jest config that aliases a name your app installs (`"@acme/browser": resolve(__dirname, "../browser/src")`, for that package's own tests) made the name look like a load that could go anywhere, in every test of the repository. The alias is now followed to its target: the test may load that source too, and the mock counts only if the source can reach the read. A target that is a package's directory counts as every file in it. A target that is code the pass can't read, or that names no file, still counts as reaching.
  - A product module whose name merely contains "config" (`flagConfigApi.ts`) was read as a runner config, so its plain imports of packages looked like aliases. Only files named like configs are read as one now: `config` or `workspace` as a separate part of the name (`vite.config.ts`, `vite.config.base.ts`, `jest-config.js`, `config.ts`), or a Babel config. A file with `config` anywhere in its name still counts unless product code imports it (a test file doesn't count) and no config names it, so a helper your configs load is read whatever loader they use (`tsImport`, `jiti`, `bundleRequire`); so does every file such a config loads, directly or through modules of any name or a workspace package. If such a config makes a load the pass can't follow, every package counts as possibly aliased: only `import`/`export … from`, `import("…")` and a direct `require("…")` of a literal path are followed, with `#` names read through the `package.json` `imports` map; `createRequire`, `module.require`, a `require` held in a variable, `jiti`, `import.meta.resolve`, a computed or missing path, a `file:` URL and a package installed from a path or linked into `node_modules` all count as loads it can't follow.
- TypeScript/JavaScript: when deciding whether a test can reach a read, a config that loads a package's own plugin (`import ui from "acme-ui/vite"` in `vite.config.base.ts`) now counts as possibly redirecting that package even when the file spells no alias, and an alias target built by a call other than `path.resolve`, `join`, `normalize`, `fileURLToPath` or `new URL` is no longer read as a path.
- TypeScript/JavaScript: when deciding whether a test can reach a read, every alias entry that matches a name now counts, not only the first (Vite's and Vitest's configs may map it to different files), and an alias pattern in JavaScript-only regex syntax counts as matching with a target that may be anything. A package directory with no script in the repository, `require.resolve`, `import.meta.resolve`, an array's `join` and `process.cwd()` are no longer read as alias paths.
- TypeScript/JavaScript: a test file whose imports include a relative load of a data file (`import spec from '../../openapi.json'`, a stylesheet, an image, a font) was treated as possibly reaching every module, so a mock in it of the module a flag read goes through refused the whole removal. Such a load reads the file's content and reaches no module, so the test is scoped by its other imports again. A load that may be code (a missing file, `.wasm`, a `?worker` script) still counts.
- TypeScript/JavaScript: a module mock in one test file no longer refuses a flag whose read that test cannot reach, in three layouts where it did. Jest and Vitest give each test file its own module registry, so such a mock counts only when the test's imports may reach the read, but three common layouts made every import look as if it might:
  - A runner config that loads the runner (`import { defineConfig } from "vitest/config"`) was read as aliasing it, so `"vitest"` itself looked like a load that could go anywhere.
  - In a Vite app's solution `tsconfig.json` (`files: []` plus references to `src` and the Vite config), a test helper outside both was in no config, and every bare name it loaded was assumed to be a file of the repository.
  - An app that installs a package from the registry was taken to load the repository's own package of that name, even when the app is no workspace member. This happens in a monorepo that publishes its own SDK.

  When the runner resolves a test's imports, every config of the repository is still read, but a package name now counts only where a string begins with it, as in `"react"`, `"react/jsx-runtime"` and `"^react$"`. It does not count in `"react-dom"` or a lint rule name. A load that takes only types, or only Vitest's or Vite's own config helpers (`defineConfig`, `mergeConfig`, …), does not count, and neither does a `dedupe`, `external` or `manualChunks` entry. A package's own plugin import still counts.

  A solution config whose references don't compile the file is read under every reading it could apply. A same-named package elsewhere in the repository is set aside only when the app declares it by a plain version, holds its own lockfile, and no workspace can include it. A workspace glob that uses braces or extglob syntax is assumed to include the app.
- TypeScript and JavaScript: a direct read through an npm package client (`posthog.isFeatureEnabled("k")`) is no longer folded when a single test file whose imports may reach it spies on the client, writes to it, mocks the package or calls anything on it but a read; the flag is refused and the test file and line are named. Before, only a setup file driving the package was seen, and the test went red after the fold.
- TypeScript and JavaScript: a manual mock of that package (`__mocks__/posthog-js.ts`), which Jest applies to every test, refuses the flag too.
- TypeScript and JavaScript: a factory's members tested with a table of objects (`describe.each([{ method: "isNewCheckoutEnabled", key: "new-checkout" }, …] as const)("$method", ({ method, key }) => … flags[method](…) …)`) no longer keep every member: the row naming the removed member is cut with it, and a table that does not name it no longer blocks its removal. Other fields may hold any literal (`expected: false`). A row is cut only when the table's test runs nothing but the factory, the member, `expect` with non-snapshot matchers, `vi.fn()` stubs, nested `it`/`test`, and helpers of its own file that do only the same, and writes nothing it did not declare; anything else (an imported helper, a constructor, a snapshot, a push into module-level state) keeps the row and refuses the flag, since another test, a hook or a stored snapshot could see the cut. So does a file with an `afterAll`, an `afterEach`/`beforeEach` that writes shared state, or an `expect.extend` (there or in a runner setup file). When the cut empties the table, a helper function or type of the file that only the table used goes with it; a helper whose deletion could change what the file runs (a `const` of a computed value, a class) refuses the flag instead.
- TypeScript and JavaScript: a flag read returned from an unannotated function or getter (`get enabled() { return flags.isOn("new-checkout"); }`) is now removed when the accessor it calls is proven to return no Promise, instead of refusing the flag.
- JavaScript: a CommonJS module's reads of its own export (`module.exports.isOn(flag)`) are judged by the module's declaration, and a property written onto a new instance in a class constructor (`this.isOn = isOn`) no longer counts as a possibly-async declaration of the accessor.
- TypeScript and JavaScript: a comment that mentions `rewire` no longer makes the action treat the repository as using the rewire API, which had made every un-awaited read in it refuse.
- JavaScript: a flag read through a module (`flags.isOn("new-checkout")`, `flags = require("./flags")`) is no longer removed when any code in the repository may replace the accessor by a write that names no member (`flags[name] = …`, `Object.assign(module.exports, impl)`, `_.set(flags, name, …)`, `Object.defineProperty(flags, name, …)`, a computed write onto an object it cannot trace) with a value that may be a function. Such a write could make the read return a Promise; the flag is now refused instead.
- TypeScript and JavaScript: an un-awaited read of an accessor with its key at an index (`isOn[1]`) is no longer folded when its declaration in your repository may return a Promise without saying so (no return type over a body that returns a call, an anonymous `export default async` arrow, a return type that aliases a Promise, a generic whose default is a Promise, or a `const` holding what a wrapper function returns). The declaration the call reaches directly must now be proven synchronous, or the flag is refused with the declaration named; a declaration outside the repository keeps the previous rule.
- TypeScript and JavaScript: an un-awaited read of a plain accessor imported from an anonymous default export, a renamed export or a default-exported binding that may return a Promise is refused in a condition or when bound and tested, where it used to fold.
- TypeScript/JavaScript: a test runner loader that is not called directly with a literal (`vi.importActual.call(vi, name)`, `vi["importActual"](name)`, `const { importActual } = vi`, a copy of `vi` or `jest` read by a computed name), SystemJS's `System.import`, webpack's `__non_webpack_require__`, `globalThis["eval"]` and a computed member of the global object now count as loads that may reach a flag read. Before, a mock in a test whose imports reached the read only that way did not refuse the flag, so the removal could change what that test sees.
- TypeScript/JavaScript: a test that may reach a flag read and loads a module by a specifier that cannot be read (`import(name)`, `vi.importActual.call(vi, "./client")`), or mocks one other than by a direct `vi.mock(…)` call (`vi["mock"](…)`, `(0, vi.mock)(…)`, `const m = vi.mock`), now refuses the flag instead of folding the read.
- TypeScript/JavaScript: `v.importActual("./x")` through a renamed runner import, and `vitest.importActual("./x")`, are now followed as loads of that file. The same call on a receiver the pass does not track as the runner (`V.vi.importActual(…)` through a namespace import, `g.vi.importActual(…)` with `const g = globalThis`) counts as a load it cannot read, as does a copy of the global object.
- TypeScript/JavaScript: a load whose specifier is built only from literals (`import("./cli" + "ent")`, ``vi.importActual(`./cli${e}`)``, `require(path.join(__dirname, "client"))`) is now read as the literal it builds, and so is a module mock's (`vi.mock("./cli" + "ent", …)`): a test that loads or mocks the client that way counts even when it never spells the client's name, and one that loads another module that way keeps the test scoped.
- TypeScript and JavaScript: a test's module mock of a module in your repository is spared as "answering the value the removal keeps" only when that answer is certain. The read was folded, and the test then failed, when the mock answered otherwise first (`vi.fn().mockReturnValueOnce(false).mockReturnValue(true)`), when a reset or restore wiped its answer (`vi.resetAllMocks()` in a hook, `mockReset`/`restoreMocks` in a vitest config, `resetMocks`/`restoreMocks` in a Jest config or `package.json`, including the create-react-app default), when the test stubbed the mocked function again (`vi.mocked(useFlag).mockReturnValue(false)`), when the factory spread a different module (`...(await vi.importActual("./fake-flags"))`), or when the answering function was `async` (its Promise is always truthy). Each of these now refuses the flag. A runner configuration this cannot read (it does not parse, computes a key, imports another package's configuration or preset, or lists setup files it cannot find) counts as resetting mocks.
- TypeScript and JavaScript: the same check now follows every file the test loads the way the read's route is resolved (`paths` aliases such as `@/`, a solution-style `tsconfig`, workspace packages), and refuses a load it cannot resolve, an `import.meta.glob`, `mockThrow`/`mockThrowOnce`, a computed member of `vi` or `jest`, an `unmock`, a reset inside another module's mock, a stub in a setup file your runner lists, a helper under `__tests__/` that is not itself a `.test.`/`.spec.` file, a test script that points the runner at another config, project or workspace, and a project that extends a config by name. A mock answering with a plain function (not a `vi.fn`) is no longer refused because of a reset, which touches mock functions only; a reset option set to a literal `false` no longer counts; and a `vitest.setup.*` or `jest.setup.*` file is read only as the setup file a config lists.
- TypeScript and JavaScript: in that check, a runner alias that rewrites a relative style or data import (a vite `find` regex, a jest `moduleNameMapper` pattern) is now followed to the code it loads, and a pattern that cannot be evaluated refuses. Bare Node built-ins (`fs`, `path`) count as packages, a `moduleNameMapper` entry redirects only the imports it matches, and a Babel config whose presets and plugins are the standard syntax ones no longer refuses.
- TypeScript and JavaScript: a test's module mock that answers the value the removal keeps is spared only when the test's whole run environment is one the action reads. A JSX import source (a `@jsxImportSource` comment, `jsxImportSource` in a `tsconfig`, `esbuild`, `oxc` or a plugin, Babel's `importSource`), an inline vite plugin, a vite alias and a jest `moduleNameMapper` that send an import to different files, a pnpm `overrides` entry or `.pnpmfile`, a jest `transform` that runs code for style files, a Babel config under another name or with options that load code (`moduleName`), jest's `rootDir` option, vitest's `test.alias` (which wins over `resolve.alias`), a `/`-prefixed alias target read under `root`, svgr's `jsxRuntimeImport`, SvelteKit's `kit.alias`, jsdom's `runScripts`, a string `diff` (a module vitest loads in the test worker), a custom coverage provider, `poolOptions` `execArgv`, and a browser instance's `setupFiles` or `testerHtmlPath` could each make the test load code that changes the mock's answer, and the flag was folded; each now refuses. Root and sibling `__mocks__` files, a module's twin under another extension or as a directory index, and every code file a path in a runner option names are read as the test's loads.
- TypeScript and JavaScript: an accessor whose declaration returns something other than a boolean (`variant(key: string): string`, a number, a string-literal union, an enum, a `Promise<string>`, or a JSDoc `@returns {string}`) no longer has its reads replaced by `true`/`false`. A read such as `variant("new-checkout") === "blue"` used to become `true === "blue"`; the flag is now refused, with the declaration named.
- TypeScript/JavaScript: an exported flag table is no longer emptied when another package of the repository can still load it. A load whose specifier starts with a package name followed by a computed part (`` import(`pkg/${name}`) ``, `require('pkg/' + name)`), a literal `..` after a package name (`require('pkg/../../app/flags')`), an undeclared name that a hoisted install can link to the table's package, a `#` subpath import, a bundler alias or a tsconfig `paths` entry used to count only in packages that depend on the table's; each now keeps the entry wherever it stands. An alias to a path in the table's package (its build output) keeps it too.
- TypeScript/JavaScript: a path built from `__dirname` or `import.meta.dirname` is read as the file's own directory only when the file does not declare, import or assign that name itself (an ES module's `const __dirname = …`, a parameter), and has no `with` or `eval`.
- TypeScript/JavaScript: a `tsconfig.json` that extends an installed package (`"extends": "astro/tsconfigs/strict"`) is now read from `node_modules` when deciding whether a bare import can be a file of the repository, instead of counting as unreadable. Without an install it still counts as unreadable.
- TypeScript/JavaScript: an import of a package that is installed but not declared in any `package.json` above the importing file no longer keeps an exported flag table, when the package is a real registry install, no `package.json` in the repository has its name or links it, and nothing in the repository redirects bare imports (`NODE_PATH`, a `NODE_OPTIONS` that loads code, a Node loader flag, Jest or bundler module directories, webpack `resolve.modules`, `_moduleAliases`, an import map, install scripts that link, copy or run repository scripts, Yarn `packageExtensions` or Plug'n'Play).
- TypeScript/JavaScript: when a flag-keyed table (a flag registry such as `export const FLAGS = { 'my-flag': { default: false } }`) is kept because something reads it by a key the run cannot see, the pull request now always says so under "deliberately left in place". Before, a removal that also had to be redone without its entry deletions dropped that reason, and the table appeared only in the list of files that still name the flag. A mention in the table's own file that kept it is now named with its line (for example line 14, `FLAGS[key]`), and the table is listed once rather than once per language pass.
- TypeScript/JavaScript: a test that loaded a flag registry through `vi.importActual`, `jest.requireActual` or the loader a `vi.mock` factory is handed, and read it by a key computed at run time, did not keep the registry's entry. Those loads are read like imports now, through `vi`, `jest` or `vitest`, a runner's mock object imported under another name (`import { vi as v } from 'vitest'`), or Bun's `mock.module`. A mock that hands the real registry on (`{ ...actual, FLAGS: { ...actual.FLAGS, extra } }`) still lets the entry go.

## 2.23.0

### Added

- TypeScript, TSX, JavaScript and JSX: a negated accessor (`!isDisabled`) reading a key constant declared in another file (`isDisabled(KEY)` with `import { KEY } from "./keys"`, a namespace import, an alias, a barrel, an `as const` entry) is now folded to the opposite literal, and the constant goes when nothing else reads it, as for an ordinary accessor. It used to be left and listed as `not-a-read`.

### Changed

- Ruby: when a removal promotes the `elsif` after a dead `if`, the `else` and `end` keep the column the `if` had, instead of moving to the start of the line. A heredoc in that `elsif`'s condition, a `=begin`/`=end` comment ending its body and the one-line `elsif q then w` form no longer stop the promotion.
- Ruby: a literal condition you wrote yourself (`if true`, `unless false`, `elsif true`, `while false`, a modifier, a ternary, `case … when true`) next to a flag read is left as written; only the literals the removal produced are folded. A dead `elsif false` the removal produced further down a chain is removed with its body.
- Swift: an `if true`/`if false`, `else if` or ternary on a literal you wrote yourself next to a flag read is left as written, along with `while false`, a `guard` on a literal and your own labels; only the literals the removal produced are folded.
- Python: when a removal promotes the `elif` after a dead `if`, or lifts an `else` body in place of a dead `if`, the comments written between them are kept above the code that stays. Code after a `return`, `break` or `raise` in a lifted `else` body is deleted even when the body starts with a comment.
- Swift: a line starting with `(` after a dotted name (`let processor = options.processor` followed by `(options.queue ?? fallback).execute { … }`) is read as the new statement it is, so a file holding one is no longer refused.
- Swift: a flag read bound by an `async let` in an `async` function is now inlined into its `await`, and the `await` goes with it; it used to be refused. In an untyped closure it is still refused.
- Swift: where the fold leaves only `true` or `false` under a `try!` (`if try! <read> {`), the `try!` goes with it; the flag used to be refused.

### Fixed

- C#: a type declared in a file-based app (a `.cs` file with `#:` lines), in the global namespace or any other, is no longer treated as visible from every other file. An app is a compilation of its own, so a type it declares with the wrapper's interface name made every wrapper read in the repository's ordinary projects come back `import-unresolved`, and the wrapper was kept. Such a type is now visible only inside its own file.
- Go: a read whose value is discarded and whose context is `context.Background()` or `context.TODO()` (as a statement, or after `go` or `defer`, for the `BoolVariation` and OpenFeature `Boolean` reads) is now deleted, as it already was in value position, instead of refusing the flag. Through a shadowed `context`, or any other call, the call is kept as `_ = <call>`.
- Go and Java: when a discarded read is refused because its receiver or arguments run code, the reason now says so and quotes the statement, instead of "a boolean literal was left standing as a statement".
- Java: code left after a removal could fail to compile with "unreachable statement". When the removal made a `try` return on every path, made a `finally`, a loop condition or a `switch` case group stop, or left a `break`, `continue` or `throw` behind, the statements after it stayed. They are now deleted, as javac requires. Check Java removals already merged for an "unreachable statement" build error.
- C#, Kotlin and PHP: when a removal leaves a `return` (C# and PHP also `break`, `continue` and `throw`), every statement after it in that block or `switch` section is deleted, top-level statements included, not only the next one. The tail that stayed was dead code the compiler warns about (C# CS0162, an error under `TreatWarningsAsErrors`; Kotlin's unreachable-code warning). Check C# removals already merged for CS0162.
- PHP: a bare `{ … }` block you wrote next to a flag read could keep the removal's own `{ return …; }` standing, and the code after it stayed. Only the block the removal created is unwrapped now. Check PHP removals already merged for a bare block ending in `return` with code after it.
- Ruby: a parenthesised group holding the removal's literal next to another statement (`(<read>; x)`) was taken for the literal alone, so the other statement was dropped and the condition could take the wrong branch. Only a group whose one statement is the literal is folded now. Check Ruby removals already merged for a condition that held such a group.
- Ruby: a removal could cut a heredoc away from its opener, or keep an opener while deleting its body, so the heredoc's text ran as code. An edit now moves or deletes a heredoc whole, or is withheld. Check Ruby removals already merged whose changed lines held a heredoc (`<<~TAG`).
- Swift: a `case` of a `switch` whose only statement was your own `if false { … }` was deleted, so its value fell through to `default`, and a nested ternary without parentheses (`flag ? 5 : q ? 1 : 2`) could fold to code that does not compile or that picks a different value. Both are left as written now. Check Swift removals already merged for a missing `switch` case or a nested ternary.
- Go: a literal local passed by address inside the flag read's own arguments (`fallback := true`, then `client.IsEnabled("flag", Opts{Fallback: &fallback})`) no longer refuses the flag. A spelling inside the call being folded away goes with it, so it is not counted against inlining the result, and the local it leaves unused is removed. A spelling of the same name outside the read still counts.
- Python: an accessor that is an `async def` is no longer folded when it is read without `await`. A coroutine is always truthy, so `if is_on(ctx, "key"):` took the true branch whatever the flag served, and the removal changed which branch ran (a `False` treatment turned a truthy result into a falsy one, and a negated accessor was wrong the same way). A directly awaited read folds as before. Any other read refuses the flag, naming the file, the line and why the accessor is async (declared in the file, imported, a module attribute, or a method), and so does a read whose callee cannot be resolved when the file defines or imports an `async def` of that name.
- TypeScript and JavaScript: a function wrapper whose client is reached through a member of an object or class of your repository (`flags.get().isEnabled(...)`, `Flags.client.isEnabled(...)` with a static getter) was inlined even when that member returns a client a test can swap (a `let` a setter assigns). The member is now followed into the method, getter, property or static field it names, and the flag is refused unless what it returns is proven fixed.
- TypeScript and JavaScript: a helper that only tests and setup files import, and that changes what an SDK client answers (`posthog.featureFlags.override(...)`), now counts as test code, so a wrapper over that client is refused when tests call it, even when the helper does not spell the flag's key.
- TypeScript and JavaScript: a test that replaces the module declaring the flag's key constant (`vi.mock("./keys", () => ({ K: "other" }))`, `jest.mock`, `doMock`, `jest.unstable_mockModule`, `jest.setMock`, or a `__mocks__` file beside the module), directly or through a barrel, now refuses the flag. The read was folded as this flag's although that test hands it another key, so the test silently exercised another path after the removal.
- TypeScript, TSX, JavaScript and JSX: an un-awaited read of a negated accessor that may return a Promise (`if (sdk.isDisabled("key"))` with `isDisabled` declared `async`) was folded to a literal, although a Promise in a condition is always truthy. It now refuses the flag, as the same read of an ordinary accessor does.
- Python: a constant of the same file read only by negated accessors (`K = "key"`, `if is_off(K):`) was kept after every read folded. It now goes, like one an ordinary accessor reads.
- TypeScript and JavaScript: an un-awaited read of an accessor with its key at another argument (`isEnabled[1]`, read as `isOn(ctx, "key")`) was folded to a literal without checking whether it may return a Promise, although a Promise is always truthy. Now, when any declaration of the accessor (or its receiver's declared type) is or could be async, the flag is refused unless the read is the direct operand of `await`, whatever uses the result (a condition, `&&`, `||`, `Boolean(...)`, a template, `===`, a bound name, an object property, a returned wrapper).
- TypeScript and JavaScript: a key constant declared in a published package (a `package.json` that names a package and is not `private`, with or without `main` or `exports`), and a barrel line of one, was deleted once the reads in the repository folded, breaking the package's consumers, who import it by name or by path. Its reads still fold; the declaration and the barrel line now stay, listed as `unsupported-form`.
- TypeScript and JavaScript: a read of a default export holding the flag key through a `.js` barrel (`export { default as F } from "./keys.js"`) was never followed, and so never folded. It now folds like one through a `.ts` barrel, and the barrel line is listed.
- TypeScript and JavaScript: a read whose client a test drives through the client's own module was folded, and that test then asserted what the read used to return. This covered a spy or `Object.assign` on the client, a write to an object a getter returns (`holder.c = fake`), a call of another function of the module (`client.override(...)`, `setClient(fake)`), an alias, a cast or an argument, a renamed export, and a module mock (`vi.mock("./client", …)`), however the mock object is named (`import { vi as v }`, `const { mock } = vi`, `vitest.mock`, `vi.mock<…>`, Bun's `mock.module`), and a `proxyquire` stub of such a module or a `rewire` `__set__` (or `babel-plugin-rewire` `__Rewire__`) on the code holding the read. Such a test now refuses the flag, for a read in your code and for a keyless wrapper's read alike. The module declaring the flag's key constant counts the same way: a mock of it, a spy on a constant (`vi.spyOn(keys, "K", "get")`, `jest.replaceProperty`), a `moduleNameMapper` stub or an aliased mock. So do a test writing an environment variable or global that the client's getter reads, and a setup file that drives an npm package client for every test. Under Jest or Vitest, which give each test file its own modules, a test file counts only when its imports may reach the read; a partial mock that keeps the real module's exports, or that answers the kept value, is no drive. A bare specifier that a `baseUrl`, `paths` entry, workspace package or alias can read as a file of your repository is one of your modules here, even when it shares its name with a Node built-in or a dependency, and a `moduleNameMapper` target written without an extension (`<rootDir>/src/client`) names that file.
- TypeScript and JavaScript: setup files named by a Jest or Vitest configuration loaded with `--config`/`-c` from a `package.json` script, and Mocha's `require`/`file` (`.mocharc.*`, the `mocha` key of `package.json`, `--require`/`--file`), now count as test code.
- TypeScript and JavaScript: a wrapper over a client chosen by a ternary (`process.env.X ? on : fixed`) was inlined as if the client were fixed. The condition's names must now be proven fixed too.

## 2.22.0

### Added

- C#: a wrapper read inside a C# 14 file-based app (a `.cs` file with `#:project`, `#:package`, `#:sdk` or `#:property` lines that `dotnet run app.cs` builds on its own) is now folded when the app's `#:project` directives reach the wrapper's project, the way a `<ProjectReference>` does. An app that references no project holding the wrapper is left alone and no longer keeps the wrapper. `#:package` is treated like a `<PackageReference>`.
- An app this tool cannot model exactly still keeps the wrapper, as `import-unresolved`, and the report now names the directive: a `#:sdk` other than `Microsoft.NET.Sdk`, a `#:property` that may change what the file compiles or how names bind (`ImplicitUsings`, `RootNamespace`, `DefineConstants`, `EnableDefaultCompileItems`, any expression), an unknown directive, a `#:project` that is not exactly one project of the repository, a `#:` line after code, a `Directory.Build.props`/`.targets` above the file, or an app inside a project's own directory.
- A C# file with a line break the parser may not share with the compiler (a lone carriage return, U+0085, U+2028, U+2029) keeps the wrapper when it spells the wrapper's name (`unparsed-mention`), instead of being rewritten as if it held no read. File-based apps are folded only in a checkout with a project file, for a wrapper that belongs to a project, and with no symbolic link to C# source; elsewhere they keep the wrapper as before.
- TypeScript and JavaScript: a flag key held by a module's default export (`export default 'key'`, `export default K`, `export { K as default }`) is now folded where it is read through a default import (`import F from "./keys"`, `import { default as F }`, or a barrel's `export { default as F } from`). The default export itself and any barrel line that hands it on are kept and listed as `unsupported-form`. A default export that is not provably the key (an object, a call, a `let`) is listed, and the files that take it are left unchanged.
- TypeScript and JavaScript: a flag key held in a constructed static field, `static readonly NEW_CHECKOUT = new FeatureFlag("new-checkout")` read as `Flags.NEW_CHECKOUT.key`, is now resolved. The class is proven the way a constructed constant's is (no `extends` or decorator, a constructor that only stores its arguments, the key kept unmodified, no file reaching the class's prototype), and the member the read must spell (`key`, `id`, `name`) is taken from the constructor. Any other mention of the holder (the holder itself passed on, a write to its field, `Object.assign`, `Object.values(Flags)`) keeps every read of it and is named. A holder that cannot be proven is still reported as `unsupported-form`.
- TypeScript and JavaScript: a key registry written as a class expression, `export const Flags = class { static readonly X = "key" }`, is treated like the class declaration when the `const` binds that class expression itself (no `let`/`var`, type annotation, `extends`, or wrapping call such as `mixin(class { ... })`, which are reported).

### Changed

- Swift: a keyless wrapper marked `@MainActor` (`@MainActor static var isEnabled: Bool { … }`) is now inlined and deleted like any other, instead of being kept as `annotated` with every reader left for you. A reader off the main actor (`await Experiment.isEnabled`) loses the `await` with the read where the code around it is written `async`; elsewhere, or inside an `await` that covers more than the read, the read is left in place and listed as `awaited`.

### Fixed

- C#: a fold that removed the only call to a local function left the function declared and never used, which fails a build with `TreatWarningsAsErrors` (CS8321). The local function is now deleted, together with a local or another local function only it used. It stays when anything else in the file still names it (a delegate, `nameof`, a string, a comment), when it carries an attribute or is `extern`, when a method of the same name exists in the file, or when a preprocessor directive sits beside it.
- C#: removing a flag read from an `if` in top-level statements (`Program.cs` without a `Main` method) no longer leaves an empty `{ }` behind when the branch is deleted, or wraps the kept branch in a bare `{ ... }`. The statements are now spliced in place or deleted, as they already were inside a method. A kept branch that declares a local variable still keeps its braces. Check removals already merged for a stray `{ }` at the top level of such a file.
- Swift: a flag check in top-level code (`main.swift`, a script) is removed the way one in a function is. Served false, a dead `if` is now deleted (before, the file was refused as a removal that stopped part-way, and the flag was not removed), and so is a `while` loop the removal made `while false` (before, it was left standing).
- ERB: a view that reads the flag through a helper method, and that the transform engine will not rewrite (for example, guards written with and without trim markers in the same file), is refused with the engine's reason. Before, the reason given was an internal marker left in place of the read.
- Blade: a Vue or Alpine event attribute with a colon, such as `@update:model-value="…"`, inside a flag's `@if` or `@feature` is no longer read as an unknown directive, so the view is no longer skipped.
- Blade: a Blade directive name followed by `=` (`@else="1"`) is no longer taken for an event attribute. Inside a flag's `@if` the view is listed and left as it is, instead of being rewritten around it.
- An ERB guard was removed in a way that changed what Rails renders (extra blank lines, or lines joined or indented differently) when its tags were written with a trim marker on one side only (`<%- if flag? %>`, `<% if flag? -%>`), mixed `<%- … -%>` with plain tags, followed text or a blank on their line, shared a line with another tag, or left a block helper (`<%= helper do %>`) with no literal text in its body. A removal now deletes or changes a statement tag only when each one starts its line after spaces or tabs, ends it at the newline, is alone on it, and spells the same marker form as every other tag the removal deletes or changes in the file; any other ERB file is refused and named, with the reason, instead of rewritten. Check ERB removals already merged for these shapes and compare the rendered pages.
- An ERB view the transform engine rewrote but could not turn back into a template that renders the same is now reported as a refusal with the engine's reason, instead of as nothing to remove. A view it could not read at all (a byte-order mark, a template that does not parse) stays in the pull request's list of files left untouched, now with the engine's reason beside it.
- Swift: a flag check whose block is followed by a line starting with `[` or `(` (`if legacy { return }` followed by `["cart", "payment"].forEach { … }`) is no longer rewritten wrongly. The Swift grammar read that line as part of the condition, so a removal could delete the `let` the check read and leave `if legacy` with nothing bound, or leave `if true` with no body; neither compiles. Swift starts a new statement on such a line, and the grammar now reads it that way too, so the flag check is now removed correctly and that line stays a statement of its own; a file the grammar still misreads (a line starting with `(` after a `let` bound to a dotted name) is refused and listed in the run's output. If you merged a Swift removal before this release, check any `if`, `while` or `guard` it touched that was followed by a line starting with `[` or `(`.

- Swift: a flag read that initializes one of several names in one declaration (`let legacy = client.boolVariation(…), count = other()`) is no longer rewritten wrongly: the removal deleted the whole declaration and left `count` unbound, which does not compile. Such a file is now refused. A read bound by an `async let` is refused too, where the removal used to leave `await true`, which fails a build that treats warnings as errors. If you merged a Swift removal before this release, check any multi-name `let` or `var`, or `async let`, it touched.
- Ruby and ERB: a removal that deleted the only assignment of a local variable that is read later is now refused. Ruby declares a local where its assignment appears, even when it never runs, so `y = 1 if <flag>` followed by `puts y.inspect` prints `nil`; once the dead assignment was deleted, the read became a method call (a `NameError`, or the wrong value where a method of that name exists), in `.rb` files and in `.erb` templates alike. Each bare identifier is now resolved the way Ruby's parser resolves it, before and after, and the file is left alone with the reason when a read changes meaning. If you merged a Ruby or ERB removal before this fix, check it for a `NameError` or a method called where a local used to be read.
- TypeScript and JavaScript: a default export of a `let` or `var` holding the flag key was skipped without a word. It is now listed as `unsupported-form`.
- A negated accessor (`!isDisabled`) bound to a `const` in TypeScript, TSX, JavaScript or JSX is now propagated the way the positive accessor is. `const DISABLED = isDisabled('key');` used to be left as `const DISABLED = false;` with its ternary or `if` standing; it is now removed and every use is folded to the opposite of the served value, including in a file that reads both `isEnabled` and `isDisabled`.
- TypeScript and JavaScript: a key registry (an `as const` object, or a class with `static readonly` fields) that another file rewrote at run time was still treated as holding its key: `(Flags as any).X = "y"`, `Object.defineProperty(Flags, "X", …)`, `Reflect.set`, `Object.assign(Flags, …)`, `delete Flags.X`, `Object.setPrototypeOf`, the registry aliased or handed to another function. The use was named in the report, but the reads of the key were still removed as if the value never changed. Now every use of the registry keeps all its reads and is named, except these read-only ones: `Object.values`, `Object.keys`, `Object.entries`, `Object.getOwnPropertyNames`, `Object.freeze` or `Object.isFrozen` with the registry as the only argument, `JSON.stringify` with it as the only argument (on the global `Object` or `JSON`), a spread into an object literal, `typeof`, and `"key" in` with a string literal. `new`, `extends`, `instanceof` and any other use keep the reads. If your code writes to a key registry at run time, check removals already merged for that flag: a read may have been folded to the wrong branch.
- Ruby, Python, Go, Kotlin, Dart, C#, PHP, TypeScript and JavaScript: a removal no longer deletes code you wrote after a `return`, `raise`, `throw`, `break` or `continue` of your own. Before, it deleted that code whenever the same function also held a flag read the removal folded; only code the fold itself made unreachable goes now. If a removal this Action opened has already been merged, check the functions it changed for statements after a `return` (or `raise`, `break`, `continue`) that the pull request deleted without being part of the flag.

## 2.21.0

### Added

- Ruby: tests that set the flag with Flipper (`Flipper.enable(:k)`, `Flipper.disable(:k)`) or stub its read for the key (`allow(Flipper).to receive(:enabled?).with(:k, user).and_return(true)`, or the Mocha form) are now cleaned up with the flag. A test of the removed value is deleted, a pin or stub of the kept value is deleted from its test, and a write that only resets the flag after a test or in a `teardown`/`after` hook goes. A `before`/`setup` pin of the removed value deletes the tests it governs.
- Ruby: a flag read stored in an instance variable (`@preview = Flipper.enabled?(:k)`) now has its later reads in the same method folded too (`@preview ? a : []`, `x if @preview`), when every write of that variable in the repository stores the same value. The assignment itself stays, because a view or another method may read it, and the pull request names it.

### Changed

- Blade: a directive your own code registers with `Blade::directive`, such as `@money($amount, 'GBP')`, no longer leaves a view untouched when it sits inside a flag's `@if` or `@feature`. The Action reads the registration and, when the closure only returns text built from string literals and its argument, checks each use: one that compiles to whole PHP statements or markup is kept with the code around it. A registration it cannot read keeps the old behaviour, and the view is listed in the pull request. The `@money` and `@currency` directives of `akaunting/laravel-money` are known the same way when `composer.lock` installs a release from 1.0.0 to 6.1.0.
- ERB: in an HTML template (`.html.erb`), the markup a removed `<% if %>` wrapped now moves back by the indentation the tag added, and a block removed between two blank lines leaves one blank line instead of two. Partials, ViewComponent templates, templates that use a `<pre>`, `<textarea>`, `<script>` or `<style>` element or a `white-space` style anywhere, attribute values, multi-line Ruby strings and block helpers it cannot vouch for keep their layout exactly. Other templates, such as `.text.erb` mailers, keep their indentation and blank lines exactly.

### Fixed

- Blade: raw PHP or an `@php` block inside a flag's `@if` that spells `else:` or `default:` (which the PHP grammar reads as a label) no longer lets the flag's removal drop one of its branches. The view is left as it is and listed, like any other PHP there that is not whole statements. If a removal this Action opened has already been merged, check the Blade views it changed for a flag's `@if` that lost a branch where its PHP spelled `else:` or `default:`.
- Blade: a `//` or `#` comment inside raw PHP ends at `?>`, as PHP reads it, so a directive after such a comment (`<?php // it's fine ?>`) is no longer missed when the Action checks a rewritten view.
- Blade: an Alpine or Vue event attribute with a hyphenated event name (`@modal-ok.window="…"`, `@date-picked="…"`) inside a flag's `@if` or `@feature` no longer leaves the view untouched. Like `@click="…"`, it is markup, and the flag is removed around it.
- A negated accessor (`!isDisabled`) read through a key held in an enum entry (`VOTING("k")`), a typed Go constant, an object or hash property, a constructed holder, a Ruby symbol or `%q(k)`, or a name bound to one of these, now refuses the flag instead of being left unfolded beside the flag's folded reads. If a removal this Action opened has already been merged, search it for a negated read of the flag's accessor (`!isDisabled`) that is still there: it no longer agrees with the value the rest of the removal kept.
- C#: a local declared without an initializer (`int x;`) that the removal leaves unread is now deleted with the rest of the flag's code, instead of staying behind as an unused-variable warning that fails a build treating warnings as errors.
- Ruby: a method the removal folds down to a bare `return` now comes back empty, whatever its parameters, and a bare `return` left as the last line after a `return if …` or `return unless …` is dropped. Both return `nil` exactly as before. A method left empty is named in the pull request, so a reviewer can delete it together with its callers.
- Swift: the code a removed flag leaves after an unconditional `return` is now
  deleted inside closures of a computed property (a SwiftUI `body`'s
  `.task { }`, `.onReceive { }`, `.refreshable { }`), in an initializer, a
  deinitializer, an accessor, a property observer, a subscript and a
  file-scope closure, as it already was in a function. Before, a
  `guard <flag> else { return }` there became a bare `return` with the rest
  of the closure still below it, and Swift reads `return` followed by a call
  on the next line as `return <call>`, so that call still ran. If a removal
  this Action opened has already been merged, check its closures and
  initializers for a bare `return` with code on the lines below it. A `return` left
  last in an initializer, deinitializer, setter or observer goes too, and one
  left last in a closure goes when nothing or two or more statements are left
  before it (with one statement left, removing it could change the closure's
  result type). A one-line body (`{ guard <flag> else { return }; work() }`)
  now comes out as valid code instead of failing the run.
- Swift: dead code after a `return` that declares a local function, type or
  typealias is now kept, with the bindings beside it, rather than deleted.
  Swift lets those be used above their declaration, so deleting one broke the
  code before the `return`. In a closure, a dead statement that returns a
  value is kept too, since it can decide the closure's result type.
- Swift: a removal that would leave a statement after a bare `return`, where
  Swift would run it as the returned value, is now refused instead of shipped.
  So is one that would keep a `lazy`, computed, observed, wrapped or
  `async let` binding there, which fails to link. A changed file that already
  had code after a bare `return` (Swift warns on it) is refused too.
- Swift: a `private` wrapper member of a struct or enum with an inheritance
  clause is now inlined at its callers and deleted, as one of a type with none. This is
  the usual SwiftUI shape, `private var xEnabled: Bool { flags.isEnabled("x") }`
  on a `struct … : View`, which used to be kept as `overridable` with every
  `if xEnabled` left for the reviewer. Swift does not let a `private` member
  satisfy a protocol requirement, so the conformance cannot reach it. A
  `fileprivate` member is treated the same unless its type is itself `private`
  or `fileprivate`, or its file declares a file-private protocol the type
  conforms to.
- Swift: a wrapper read as a whole `if` or `guard` condition (`if xEnabled {`)
  no longer counts as a second declaration of its name, which kept the
  wrapper and every caller unchanged.
- Swift: a file using `try` or `await` on a plain name or property right before the `{` of an `if`, `while` or `switch` (the `async let` idiom `if let detail = try? await detailTask {`, or `while let item = await queue {`) is now rewritten. Before, the Swift grammar read the `{` as a closure passed to the name, the file did not parse, and the pull request listed it as unprocessed with every flag read in it left in place.
- TypeScript and JavaScript: a flag read through a key reached by a module's default export (`import F from "./keys"` where the module does `export default 'key'`, `export default K`, `export { default as F } from`, or `module.exports = …`) is now listed as `unsupported-form` at the import or export that takes it, instead of being skipped without a word.
- Removing a flag block that was the last statement of a file no longer leaves a blank line at the end of the file, which Laravel Pint, PHP-CS-Fixer, RuboCop and Prettier reject. The blank line that separated the block from the code above it now goes with the block.

## 2.20.0

### Added

- `flag-maps`: a read of a listed map whose key is a constant declared in another file (`featureToggles[SWAP]` after `import { SWAP } from './keys'`, or `featureToggles[keys.SWAP]` through a namespace import) now folds in the same boolean positions as a same-file constant, and the constant goes once nothing else uses it. The whole-checkout key check applies to these runs too, so a write of the key anywhere still refuses the flag.
- `accessors` takes a negated read: `!isDisabled` declares a helper that
  returns `true` while the flag is off, and each of its reads is folded to the
  opposite of the served value, in every supported language but Kotlin. Quote
  the value in YAML (`accessors: 'isEnabled, !isDisabled'`). Laravel Pennant's
  `Feature::inactive('KEY')` folds with `!inactive`. A Kotlin run refuses a
  flag that a negated accessor reads, and once a removal has changed anything,
  any source file that still names a negated accessor together with the flag's
  key (or a constant holding it), such as a test double of the read, refuses
  the flag.
- A TypeScript or JavaScript key constant read through a destructured `require` of a barrel (`const { FLAG } = require("./flags")` where `./flags` re-exports it with `export *` or `export { FLAG } from`) is now folded and removed, along with the barrel's re-export line, exactly as an `import { FLAG }` through the barrel already was. This includes a renamed re-export, chained barrels, an enum behind a barrel (its reads fold, its entry stays) and, with `workspace-packages: follow`, a workspace package's barrel. A rest element, a default value, a renaming `{ FLAG: X }`, a `let`, a CommonJS barrel and the barrel object taken whole keep being reported and left alone.

### Changed

- The transform engine is now 0.61.0. It carries the C# constructor-assignment,
  Swift stored-property and Python/Ruby/ERB literal-condition fixes listed
  under Fixed.
- A `flag-maps` removal run from the GitLab CI template or the CircleCI orb is no longer refused because the flag's key is named in the run's own flag list. As on GitHub Actions, the key may appear in `.gitlab-ci.yml` only as an item of the template's `flags` input or of `FEATUREFLIP_FLAGS` on the template's job, and in `.circleci/config.yml` only as an item of the orb's `flags` parameter; any other mention, or a YAML anchor or alias, still refuses the flag.
- An accessor whose name reads as the flag's opposite (a word such as `not`,
  `disabled`, `inactive`, `off`, `hidden` or `blocked`: `isDisabled`,
  `is_not_enabled`, `featureOff`, Pennant's `inactive`) is no longer folded to
  the served value, which kept the branch the removal should have deleted. It
  is not used until you say which way it reads: write `!name` if it returns
  `true` while the flag is off, or `+name` if it returns the served value
  despite its name. Until then, each flag whose key sits in a file beside the
  name is refused, naming the accessor; other flags are unaffected. If you merged a
  removal that folded such an accessor, check which branch it kept.
- Go: when a removal deletes the setter and the `if tt.enable { ... }` that guarded it, the table field that only that `if` read is now removed too, from the struct and from every row, and the remaining columns are realigned the way `gofmt` writes them. The field stays when anything else reads it, a row is passed on whole, a comment sits beside another field, or the file was not `gofmt`-formatted to begin with.
- Go: a table held in a local (`tests := []struct{...}{...}` followed by `for _, tt := range tests`) is now recognised wherever the Action reads a table, so its default rows and unused field are handled like an inline table. Several other passes compared syntax nodes by identity, which never matched; they now compare by value.

### Fixed

- A Blade view with an inline `@section('title', $title)`, `@push('stack', $html)` or `@prepend` outside the flag's conditional is rewritten normally. Before, its computed content made the Action refuse the whole flag, rolling back every other file. The same directive inside a conditional the Action folds still leaves that view as it is and lists it.
- A C# field or property that a constructor assigns the flag no longer loses
  that assignment. Before, `ShowPlans = flags.IsEnabled("k");` was deleted
  while the member stayed, so every reader of it silently got `false` under
  the true treatment. The assignment is now folded to the literal
  (`ShowPlans = true;`) and deleted only where the member's own declaration
  already holds that same value. If you merged a C# removal where a
  constructor assigned the flag to a field or property, check it.
- A Python, Ruby or ERB removal no longer rewrites a condition you wrote as a
  literal (`if False:`, `if false`, `unless false`, `while False:`, a bare
  `true` statement) just because it stands in the same block as the flag's
  read. Before, that dead code was deleted from the pull request too, which put
  an unrelated edit in the diff, and it could stop the flag's own read from
  folding: a Ruby modifier `if` was left as `... if false` and a Python `if`
  as a stray `pass`. The same holds at the top level of an ERB template. A
  literal condition the fold itself produces is still folded; one you wrote is
  yours to judge. If you merged a Python, Ruby or ERB removal whose diff also
  deleted a literal condition you wrote, check it.
- In a GitHub Actions workflow, a `flags` input that spells the flag's key through an escape or a line continuation no longer exempts a plain mention of the key elsewhere in the workflow from the `flag-maps` check: every spelling of the key must lie inside a plainly written item of the Action's flag list, or the flag is refused. If you merged a `flag-maps` removal whose workflow
  spelled the key that way, check that nothing else still names it.
- A TypeScript or JavaScript class method or factory member that a test
  reaches without naming it, through an object the test builds with a fake
  (`flags[method]()` in a `describe.each` whose rows could not be cut,
  `Object.values(flags)`, a helper the object is handed to), now refuses the
  flag. Before, the member was kept but its read was still folded, so the pull
  request shipped a test that could only fail under the other value. If you
  merged such a removal, check its tests.
- An exported flag table is now kept whenever a module specifier written with
  an escape or a substitution appears anywhere, whichever check sees it first,
  and when component markup or another text file loads modules through
  `createRequire`, `require.context` or `__non_webpack_require__`.
- A Go test file that opens with a byte-order mark or blank lines now has its table rows for the removed flag state deleted, as it does without them. Before, the rows stayed. A Python reader file opening that way is judged by its real line ends.
- The first Swift removal in a run no longer sits for about four minutes before it does anything. One Swift rule, which deletes a dictionary entry that follows a comment, cost minutes of query analysis every time a process first touched Swift. It is now written in a form that costs milliseconds, and it matches exactly what it did before.
- Swift: a stored property assigned from the flag in an `init` (`let showPlans:
  Bool`, `showPlans = isEnabled("key")`) is no longer deleted when anything
  could still name it. The declaration was removed with the assignment, and a
  read through another value (`layout.showPlans` in a view or a test), a key
  path (`\.showPlans`), a projected `$showPlans` or a capture `[showPlans]`
  was left behind, so the result did not compile. The property is now deleted
  only when it is `private`, declared alone with no other modifier or
  attribute, and every use of its name in the type is one the rewrite replaces;
  otherwise it is kept with the assignment folded to the literal. A run that
  would still leave a deleted property named, or write a literal where a name
  is assigned, is refused instead of opened. If you merged a Swift removal
  that deleted a stored property assigned in an `init`, check that it builds.
- A TypeScript, TSX or JavaScript file that opens with a byte-order mark or blank lines and declares a key constant now has its reads of the flag folded. Before, the file was left unchanged and only a log line said so. That log line now says what to check.
- A TypeScript, TSX or JavaScript file with CRLF line endings that declares a key constant no longer refuses the whole flag as "cannot be parsed". Its reads of the flag now fold exactly as they do in the LF copy of the file, and the file stays CRLF.

## 2.19.0

### Added

- A TypeScript or JavaScript wrapper whose own tests are written once for every
  member of its factory, `describe.each(['isA', 'isB'])('%s', (method) => { ...
  buildFlags(fake)[method]() ... })`, no longer keeps the removed member. The
  row naming it is cut (the whole block when it was the only row), and the
  pull request lists it. A table that is not a literal array of strings, a
  modifier such as `.only`, or any other use of the row's name keeps the member
  as before.
- `flag-maps` input (TypeScript and JavaScript): names objects whose keys are flag keys, so that `state.featureToggles[KEY]` is a read of the flag. It folds where the read is a boolean condition (`if`, `while`, a ternary, `!`, `&&`, `||`) for a key written as a string literal or as a constant of the same file; every other position is left as written. Every object with a listed name is treated as the flag map, so list a distinctive name. A run with a folded read checks the whole checkout once, after every language pass: any file that still holds the key, however it is spelled (raw, or with `\x`, `\u`, octal, HTML-entity or `%` escapes), refuses the flag unless it is a `.md`/`.rst` document, an extension-less `CHANGELOG`/`LICENSE` file, gitignored, or the key as an item of this Action's `flags` input in a GitHub Actions workflow file (not GitLab CI or CircleCI config); submodules are searched too, and a map written through a dynamic key (`state.featureToggles[action.key] = v`) is never eligible; it refuses the flag, names the file and line and rolls everything back, as does a write to the map with a key the run cannot read. A key built from pieces at runtime and never spelled whole is not seen. A constant declared in another file, a `?? DEFAULTS[KEY]` default and a defaults object's entries are not handled yet.

### Changed

- A C# run that removes a gate and its injection point now deletes the empty
  interface, its implementations and the constructor parameters that took it
  in more cases. An implicit `new(…)` is now ruled out as a call to the
  constructor when it passes a named argument no constructor has (the
  compiler would reject it), when it is added to a list that `(list ??= [])`
  creates, or when it is an element of a collection expression passed to a
  method of its own class whose parameter is an array or a list of another
  type (only when neither that class nor any type around it has a base list or a
  C# 14 `extension` block).
- The C# options setting a removed gate read is no longer kept just because
  the repository has a method called `Bind`, `GetSection` or `Configure`
  somewhere. A method only holds it when a binding call could resolve to it
  (an extension method of a fitting size, or a method its own type or a
  derived one could call). The pull request now says "The options setting the
  family read was kept, because:" for such a case, instead of listing it
  among what the deleted family left behind.
- A comment that says `BOTH <flag> and <other> are on` (or `<flag> and
  <other> are both on`) is cut down to `<other> is on` when `<other>` is one of
  the project's flag keys, wherever it sits in a sentence and over the line
  breaks of a comment, in every language whose comments are cut.
- The pull request now lists doc comments on C# members the run edited that
  count gates ("both gates", "either flag", "two gates"), and notes when a
  `[Theory]` turned into a `[Fact]` still has a name that counts gates.
- The transform engine is now 0.59.0, the C# parser 0.24.0+canopy.1 and the
  Swift parser 0.7.4+canopy.2. C# files that use C# 14 file-based-app
  directives (`#:package`, `#:property` and the rest) now parse instead of
  being skipped, and so do Swift files with several patterns in one `catch`
  clause. A list pattern such as `x is [.., '\\', c] && y` is now read
  correctly.
- A file the transform engine cannot parse is now listed in its own block of the
  pull request, with the reason `unparseable`, in addition to the "still
  reference this flag" list. The rest of the flag is removed as before.

### Fixed

- The transform engine is now 0.60.0. These shapes used to be rewritten wrongly
  and are now either withheld or rewritten correctly. If you merged a removal
  that touched one of them, check it.
  - Python: removing the last flagged entry of a set `{k}` no longer leaves
    `{}`, which is a dict. Removing one index of a subscript `x[a, k]` no
    longer turns a tuple index into the scalar `x[a]`.
  - Swift: removing an element of a tuple `(a, k)` no longer leaves the scalar
    `(a)`.
  - Ruby: a read inside `b &(<read>) || c`, or after a bare name followed by a
    space and an operator written against its operand (`b +(x) && <read>`), is
    left as it was. Ruby decides whether that name is a call or a variable, and
    a rewrite could change which one it reads.
- TypeScript/JavaScript: `v = (await <read>) || v` with the false treatment
  used to leave `v = v`, which ESLint rejects (`no-self-assign`). The statement
  is now deleted when `v` is a parameter or top-level declaration of the
  enclosing function.
- MDX documents are read more cautiously when deciding whether they still use
  a module. A `/` in an `export`/`import` block that could open a regular
  expression now makes the rest of the document count as code, so a later
  `import` is no longer mistaken for a code sample and a wrapper is no longer
  deleted while the document still imports its module. An `import` or
  `export` line between a first-line `---` pair counts as code too. A
  document with thousands of unclosed code fences is scanned in linear time
  instead of seconds. If you merged a removal that deleted a wrapper an MDX
  document still imported, check it.
- TypeScript and JavaScript: an un-awaited property read of a key constant
  (`useFlag({ key: KEY })`) now folds when the constant has another use and its
  declaration stays, the same as the awaited read beside it. It folds only where
  the read is proven synchronous, as before; otherwise it is left whole.
- A file that declares a key constant for the flag and cannot be parsed now
  refuses the flag with a message naming that file. Before, it made the engine
  reject every other file in the run too, and the flag failed with an
  unattributed engine error.
- TypeScript and JavaScript removals could be rewritten wrongly in the shapes
  below. If you merged a removal from an earlier version that touched one of
  them, check it.
- A TypeScript or JavaScript read whose call chain is optional on any link
  (`svc?.a.useFlag({ key: 'k' })`, `svc?.client.boolVariation('k', false)`) is
  now left as written, like `useFlag?.()` already was. Folding it to `true` or
  `false` changed the value when `svc` was nullish.
- A key constant is now kept when its whole module is handed on through a
  member every object has (`m.valueOf()[key]`, `m.hasOwnProperty(...)`,
  `m.constructor`); the computed read used to return `undefined` after the
  constant was deleted.
- A boolean literal the fold leaves in an `if`, `while`, `do`, `for` or
  ternary condition, however it is wrapped (`!(ready() || true)`,
  `(track(), true)`, `(on = true)`), is now refused like the plain form,
  instead of shipping code that fails `no-constant-condition`.
- A flag-keyed table entry (`const flags = { look: true, other: false }`) is
  now deleted only when every use of the table in its own file is a literal
  read: the declaration, `flags.name` or `flags['name']`. A table holding a
  method, getter, spread or computed key, a key in a variable or
  parameter, an alias, spread, `Object.entries`, `in`, a default export, a
  script file or a file using `eval` keeps the entry. It is listed as left in
  place, and the rest of the removal ships.
- An exported flag table's entry is now also kept unless every module that can
  load it is resolved and reads the table by literal keys (relative imports,
  tsconfig paths, workspace packages, barrels and `export *`, script blocks of
  Vue, Svelte, Astro and MDX files). An unresolvable import that could be an
  alias, a dynamic `import()` or `require()`, a glob load, or a page or template
  naming the module keeps it. An unresolved relative import or a bare import
  no `package.json` declares, anywhere in the checkout, now keeps every exported
  table's entry.
- A key spelled with an escape sequence (`flags['\x6cook']`) is no longer read as
  a literal key when deciding whether a table entry can be removed.
- An import, export or `require` whose module specifier is spelled with an escape
  (`'.\x2fflags'`), a literal `module`/`node:module` specifier, and a component's
  markup that loads modules now keep an exported table's entries.

## 2.18.0

### Changed

- In a Dart package whose `pubspec.lock` resolves the Featureflip SDK to
  2.8.2, a plain `import 'package:featureflip/featureflip.dart';` that the
  removal leaves unused is now deleted, as it already was for 2.8.1 and
  earlier. Before, the import stayed in place on 2.8.2.
- The transform engine is now 0.58.0, and the C# parser 0.23.5+canopy.4. They
  carry the TypeScript/JavaScript, Python, Ruby/ERB and C# changes noted
  alongside this release.
- TypeScript and JavaScript: a flag read to the right of a call that decides
  its condition (`if (!types.has(type) || <read>)` served true, or
  `const store = isBlob(b) && !<read> && … ? x : null`) no longer refuses the
  flag. The call is kept as a statement of its own on the line above
  (`types.has(type);`) and the condition folds. This applies when the call is
  the first thing an `if`, `return` or single-name `const`/`let` directly in a
  block evaluates, and no comment sits on the line above it or on its own
  lines; other shapes
  are still refused, as before. The kept call always ends with `;`.
- JavaScript: in a CommonJS file (one that assigns `module.exports` or
  `exports.name` at its top level), a top-level constant the removal leaves
  unread is now deleted, as it already was in an ES module or a file that
  calls `require`.
- TypeScript and JavaScript: an in-repository flag wrapper with no return type
  whose returns are certainly booleans from built-ins now counts as
  synchronous, so its reads fold instead of refusing the flag. That covers
  `Boolean(…)`, `Object.hasOwn(…)`, `Array.isArray(…)`,
  `includes`/`has`/`some`/`every` on a module-private array, `Set` or `Map`,
  and a read of a module-private table of `true`/`false` values with a boolean
  fallback (`flags[name] ?? false`, `flags[name] || false`). The built-ins are
  not trusted where the file rebinds their names or the repository (including
  component and HTML `<script>` blocks) patches them.
- TypeScript and JavaScript: an un-awaited read of a property-keyed accessor
  whose key is a constant of the same file (`useFlag({ key: KEY })`) now folds
  under the same synchronous-evidence rules as a string-literal key, and the
  constant is deleted with its last read.

### Fixed

- C#: one file that does not parse no longer stops every keyless wrapper
  from being inlined. A `nameof(x)` inside a parse error used to count as a
  possible declaration of something named `nameof`, so every
  `GetProperty(nameof(…))` in the repository counted as a lookup by a
  computed name, and every string spelling the wrapper's member name (an
  `"IsEnabled"` in a validation message or an EF model snapshot) kept the
  wrapper. A `nameof` the parser still read as a call inside an error-free
  body, initializer or argument list now counts as a call.
- C#: `Expression.Property(target, name)` with a computed `name` no longer
  counts as a lookup on any type when `target` is a `var` local, in scope
  and never rebound, that holds `Expression.Constant(new T(…))` for a type
  `T` of the repository. It is bound to `T`, as a
  `typeof(T).GetProperty(name)` already was. Anything that could make
  `Expression` mean another type (an alias, a member, a `using static`) or
  make `new T()` create another one keeps the old reading.
- C#: a by-name lookup in a loop over a local array (of strings, or of
  `typeof(…)`) is bound to that array's values only when the local is
  declared in a block that holds the loop. A local of the same name in a
  sibling block, in another `#if` branch, or in a lambda inside a local
  function used to be taken for the loop's collection, though the compiler
  binds the loop to a field or an outer local of that name; the lookup now
  takes any name, and strings that may be that name count again. The same
  holds for an `Expression.Property` target declared in another `#if`
  branch.
  If a removal already merged inlined a keyless wrapper in a repository
  that looks members up by name in such a loop, check that nothing still
  looks the wrapper's member up.
- Python: a read compared with `None` (`<read> is not None`, `<read> is None`,
  `!= None`, `== None`) now folds to `True` or `False`, since a boolean is never
  `None`. Before, the comparison was left as `False is not None`, and an
  `assert <read> is not None` served `false` refused the whole flag as an
  assertion that "can only fail", although it always passed.
- Python: a chained comparison holding the read (`<read> == True == other`,
  `<read> is x is False`, `<read> in x == True`) is no longer folded to a
  single literal. `a == b == c` compares `a` with `b` and
  `b` with `c`, so served `true` it is `True == other`, not `True`; the run now
  leaves the chain as the fold wrote it. If a removal already merged rewrote
  such a chain, check that the condition it left still says what you meant.
- Python: `if x and <read>:` served `false` (and `x or <read>` served `true`)
  no longer deletes the condition when `x` holds an operator that can call your
  code: arithmetic (`a + b`), a comparison other than `is`/`is not` (`a < b`,
  `a in b`), a unary `-`/`~` on anything but a number, or a dict or set
  display (`{a: b}`, `{a}`). Before, whatever that
  method did was dropped with the `if`. The condition is now left as
  `if a < b and False:` for you to remove. Names, `is`, `is not` and `not`
  still fold as before. If a removal already merged deleted such a condition
  and the operator is one your own class defines, check that nothing relied on
  what it did.
- Python: an `assert` whose test only starts with the folded literal
  (`assert False == expected`, `assert False in states`) no longer refuses the
  flag as an assertion that can only fail; only a test that is the literal
  itself (`assert False`, with or without a message) is counted.
- Go, Java, TypeScript, JavaScript and Python: a flag key held in a constant
  that something else in the file also uses (a log line, a key of a defaults
  map) no longer leaves the flag untouched with only a generic "still
  references" line. When the constant cannot hold anything else at a read (a
  Go, TypeScript or JavaScript `const`, a Java `final`, or a Python module
  constant nothing rebinds or patches), its reads now fold, the constant and
  its other uses are kept, and the log names the constant.
- Every language: a file left untouched because its key constant could not be
  resolved now says so in the log, naming the file, the constant, the lines
  of its reads and the reason (a second use in C#, Kotlin, Swift, PHP and Ruby,
  a name declared twice, a `monkeypatch.setattr` of a Python constant, and so
  on). Before, nothing distinguished it from a file where nothing matched.
- TypeScript and JavaScript: a read of a key constant inside a scope that
  rebinds its name by destructuring (`const { KEY } = options`), by a nested
  `class KEY {}`, or (TypeScript) by an enum member of that name read inside
  a `namespace` merged with the enum, was folded as the constant, which
  removed the wrong branch.
  It is now left alone. If you merged a removal where a key constant's name
  was reused that way, check it.
- Go, Java and TypeScript: a flag read that comes before a key constant
  declared inside a function, or outside the block that declares it, was
  folded as that constant, though the name there means something else (a
  package-level constant, an inherited field). Such a file is now left
  untouched and the log says why. If you merged a removal where a read sat
  above a local key constant, check it.
- TypeScript: a read of a key constant inside a `namespace` (or `module`)
  body was folded as the constant, though another file can merge a member of
  that name into the namespace that wins there: a script's `namespace` of the
  same name, a `.d.ts` `declare namespace`, or a `declare module "./a"`
  augmentation of an exported one. A key constant read inside any namespace,
  or under any `declare` block, now leaves its file untouched, and the log
  says why.
- JavaScript and TypeScript: a file that calls `eval` directly no longer has
  its key constant's reads folded, since `eval` can declare a variable of the
  same name. The log names the constant and the `eval` line.
- A doc comment (`/** … */`, `///`) directly above the flag's own read, a
  variable holding it, or its registry entry is now removed with that line.
  Before, it was left behind and read as the documentation of the next
  statement.
- TypeScript and JavaScript: a flag read bound in a `const` that declares
  several names (`const on = <read>, retries = 3;`) is now inlined and its
  name removed, keeping the others. Before, `const on = true, retries = 3;`
  stayed, with every use of `on` still testing it. A literal-valued name of
  such a declaration that only the removed branch read is removed too, so
  ESLint's `no-unused-vars` no longer reports it.
- TypeScript and JavaScript: a read beside an `in` test inside a `for`
  loop's first clause (`for (let v = (<read> || 'k' in o) && z; …)`) now
  folds to `('k' in o) && z`. Before, the fold stopped at `(false || 'k' in
  o) && z`, which ESLint's `no-constant-binary-expression` reports, and a
  `for (let v = (<read> ? 'k' in o : z); …)` refused the whole flag.
- TypeScript: removing a flag's member from a `;`-separated object type
  with a comment before its `;` (`{ a?: boolean; 'k'?: boolean /* c */; b?:
  boolean }`) no longer fails the whole flag when the member sits in the
  middle, and no longer leaves the comment jammed against the next member
  when it is first. The comment goes with the member.
- TypeScript and JavaScript: a conditional spread in a call's arguments
  (`f(a, ...(<read> ? [x] : []))`) now becomes `f(a, x)` or `f(a)`, as it
  already did in an array or object literal, instead of `f(a, ...([x]))` or
  `f(a, ...([]))`. A spread the fold leaves around a name, property or call
  (`...(rows)`) loses its parentheses in any of the three. A spread literal
  that starts or ends with a comment (`f(a, ...(<read> ? [/* none */] : []))`)
  keeps its brackets instead of being spliced, which used to leave a stray
  comma and refuse the flag.
- Ruby and ERB: a fold next to code written without spaces now keeps that
  code meaning what it did. When a flag read in parentheses sits directly
  after a keyword, as in `x = b if(<read>) || :z`, the fold writes a space:
  `x = b if :z`. Before, it wrote `x = b if:z`, which Ruby reads as a call
  of `b` with an `if:` argument, so the line ran unconditionally. The same
  applies after `unless`, `and`, `or`, `while` and `rescue`. After a `:`
  or an `=`, the result keeps its parentheses: `a ? b :(:legacy)`,
  `mode:(:legacy)`, `v =(~a)`. Before, these came out as `b ::legacy` (a
  constant lookup), `level::"warn"` (which stopped the whole flag's run) and
  `v =~a` (a regex match). A literal written straight before a `?` keeps a
  pair too (`(true)?a : b`), so the ternary still folds instead of becoming
  a call of `true?`. A fold that no rule can prove safe is left in place and
  reported.
  If a removal already merged folded a Ruby read written against a keyword,
  a `:` or an `=` without a space, check the line it left.
- C#: a member under two or more attribute lists inside one `#if` block
  (`#if NET5_0_OR_GREATER`, then `[UnconditionalSuppressMessage(…)]` twice,
  then `#endif`) is now parsed and cleaned. Before, the parser could not
  read the file, so a flag read in it was left in place and reported.
- TypeScript and JavaScript: a flag wrapper that is a function declaration or
  a `const` arrow declaring a return type the run cannot read (such as
  `useFlag<K>(key: K): FlagValue<K>`) and returning Featureflip's
  `useFeatureFlag(key, fallback)` from `@featureflip/react` no longer refuses
  every flag it reads. Such a wrapper is now judged by what it returns unless
  its declared type names a Promise, and `useFeatureFlag` joins the hooks
  known to return the flag's value when its fallback is a literal, a `const`
  holding one, or a read of an `as const` registry of literals.
- TypeScript/JavaScript: a `tsconfig.json` with `references` that also lists
  files of its own (an `include`, or a `files` list that is not empty) is no
  longer treated as unreadable. Its own `paths` and `baseUrl` are read,
  through `extends`, for the files it compiles, so a `vi.mock("@/lib/...")`
  or an import through such an alias resolves instead of hiding a wrapper or
  keeping a key constant. A solution config (`"files": []` with only
  `references`) is read as before.
- TypeScript/JavaScript: a config named in `references` now counts as
  compiling a file through the `files` or `include` it inherits with
  `extends`, as the compiler reads it. An alias two such configs read
  differently is no longer resolved through only one of them.
- JavaScript/TypeScript: a key constant's module stored once in a test
  (`modules.constants = require("../src/constants")`, or a `let` assigned
  once) and then read only as `modules.constants.OTHER` no longer keeps the
  constant's declaration. Any other use of the stored module, or of the
  object holding it, still keeps it.

## 2.17.0

### Added

- Dart: a wrapper's callers are now folded when the receiver is a local or
  field initialised by a service lookup that names the wrapper's class as its
  type argument: `context.read<Flags>()`, `context.watch<Flags>()`,
  `Provider.of<Flags>(context[, listen: …])`, `getIt<Flags>()` and
  `GetIt.I<Flags>()`. The lookup is kept as a statement once nothing reads
  its result.
- Go: LaunchDarkly test data reached through a struct field (`s.td.Update(s.td.Flag(X.Key()).VariationForAll(v))`) is a proven setter when the field is declared as `*ldtestdata.TestDataSource`, so the setter goes with the flag's handle like a local `td` does.

### Changed

- The transform engine is now 0.57.0, which carries the Go, Python, TypeScript/JavaScript,
  Ruby, Swift, Kotlin and Dart changes noted alongside this release.
- Ruby, Python, Swift and Kotlin: a flag read written directly against a keyword
  (`return(<flag>) || x`, `x if(<flag>) && ready`, `guard(<flag>) || x else`,
  `else(<flag>) || x`) is now removed completely. The literal the fold writes is
  spaced from the word, where it used to be left behind in its parentheses as a
  constant condition. A Ruby `?` or `!` written straight after the read
  (`(<flag> && ok)?a: b`) is still left alone.
- TypeScript and JavaScript: in a value position (an object property, an argument,
  a return) `x && true`, `x || false`, `x && false` and `x || true` are now folded
  when `x` is a comparison or a `!`, which are always booleans, for example
  `n > 0 && <flag>` served false becomes `false`. A name or call of unknown type
  keeps the literal, because `x && true` is not `x` unless `x` is a boolean.
- Python: `a or False` and `a and True` left in a condition after a fold (`if a or
  <flag>:` served false, `if (a or <flag>) and b:` served true) are now removed at
  any depth in an `if`, `elif`, `while`, conditional-expression test or `not`.
  Value positions (`x = a or False`) keep the literal.
- Go: a name a three-part `for` clause declares and nothing reads any more
  (`for i, v := 0, rd(); i < 3; i++`) now becomes `_`, where the flag used to be
  refused as an unused variable. A read in the condition, the post statement or a
  closure keeps it.
- Dart: a `=>` body, and a `??`, `&&` or `||` chain `dart format` wrapped after its
  operators, go back on one line once the fold lets them fit, so the result stays
  `dart format`-clean.
- TypeScript and JavaScript: a bare `return` that the fold leaves as a function's
  last statement now goes even when a comment sits after it among the deleted
  statements (`no-useless-return`). The comment stays.

### Fixed

- Dart: a key held in a `const` that something else also uses (a Remote Config
  `setDefaults` map entry, a log line) no longer leaves the flag untouched
  with only a generic "still references" line. The reads of it now fold, the
  constant and its other uses are kept, and the log names the constant.

- Dart: a read of a flag key held in a constant was folded as that constant
  inside a scope that reuses the constant's name (a `for`, `catch`, `if case`,
  `switch` or record-pattern variable, or a getter or field of that name),
  which removed the wrong branch. A file where the name is spelled anywhere
  other than the declaration and plain reads is now left untouched and the log
  says where. If you merged a removal where a key constant's name was reused
  that way, check it.
- Dart: a key constant is also left alone when it is read inside a class, mixin,
  enum or extension whose members the name could come from (a supertype in
  another file, an implicit enum or extension member, or a `part` file), since
  the read could mean that member.
- TypeScript and JavaScript: a conditional object spread such as
  `...(flag && { a: 1 })` is now folded when the flag is served `false` (the
  whole spread goes, with its comma) and spread in place when served `true`.
  Before, the `false` treatment left `...(false)`, so the run refused the flag.
- JSX: a spread attribute such as `{...(flag && { a: 1 })}` served `false` is
  removed instead of leaving `{...(false)}`.
- C#, Java, Kotlin, Python, Go, Ruby, PHP, Swift and Dart: an assertion that the removal turns into one that can only fail (`Assert.True(false)`, `assertTrue(false)`, `self.assertTrue(False)`, `assert.True(t, false)`) no longer ships as a red test listed in the pull request. The flag is refused, naming the file and the assertion, so the test of the removed state can be deleted or rewritten first. An assertion that already could only fail in your code is not counted.
- The same check now recognises the null and nil forms: `Assert.Null`/`Assert.Same(null, …)`, `assertNull`/`assertEquals(null, …)`/`assertThat(…).isNull()`, `assertIsNone`/`assertIs(…, None)`/`assert … is None`, `assert.Nil`/`assert.Equal(t, nil, …)`, `be_nil`/`assert_nil`, `assertNull`/`assertSame(null, …)`, `XCTAssertNil`/`XCTAssertEqual(…, nil)`/`#expect(… == nil)`, `isNull`/`isNot(…)`. A passing null check (`Assert.NotNull(true)`) is not refused.
- Python: `assert <read> is not None` served false was rewritten to `assert False`, which turned a passing assertion into a failing one; the flag is now refused instead. If a removal from an earlier version already merged, check it for an `assert False` where the test asserted the flag's value `is not None`.
- TypeScript and JavaScript: a Jest or Vitest `expect(<flag read>)` assertion that the removal turns into one that can only fail (`expect(useFlag("k")).toBeUndefined()` becoming `expect(true).toBeUndefined()`) no longer ships as a red test. The flag is refused, naming the file and the assertion, so the test of the removed state can be deleted or rewritten first. Assertions that pass are still deleted, and one that already failed in your code is not counted.
- Go: a helper that pins only the kept value (`func enable(t, org) { featureflag.Set(org, Flag, true) }`) is cleaned up. Before, a helper was never deleted when the run could not tell which value it pinned for the other treatment, and one test setting the same flag from a variable kept every other setter of the file. The variable-valued setter and the constant it names now stay on their own, the proven setters beside them go, and the pull request lists the setter that was left.
- **JavaScript / TypeScript:** a Jest or Vitest mock of your flag accessor that answers by key (`mock.mockImplementation((n) => n === 'flag')`) no longer lets the removal open a pull request whose tests fail. A test file that spells the flag's key, mocks a module the accessor comes from, and stubs a mock (or spells the key inside the mock's factory, or stubs the accessor with `vi.mocked` or `jest.spyOn`) now refuses the flag and names the file and line. Take the flag out of those tests first, then run the removal again. Resolving such tests automatically is future work.
- A test file the run wrote back unchanged no longer appears in the pull request's list of deleted tests.
- TypeScript and JavaScript: a key constant with a trailing comment and no
  semicolon (`export const K = 'key' // owner: growth`) is now folded and
  deleted with its comment, instead of being refused as `unsupported-form`.
  One comment after the declaration is accepted, with or without a `;`.
- JavaScript and TypeScript: a flag module that reads an environment variable
  at load (`process.env.NODE_ENV === 'development'`, `import.meta.env.DEV`) is
  now treated as doing nothing when it loads, so the bare `import './flags'`
  left by a removal is deleted. Writes to the environment, calls such as
  `dotenv.config()`, reading the whole table and computed or optional reads
  still keep the import.
- **JavaScript / TypeScript:** the call kept from a local the removal left unused is written without a `;` in a file whose statements have none, so the pull request no longer adds a `semi` lint error or a Prettier diff. The `;` stays when the next line starts with a token that would otherwise continue the call.
- **JavaScript / TypeScript:** a plain comment that spells the name of an import the removal left unused no longer keeps that import (ESLint's `no-unused-vars` does not count a comment as a use). The comment stays. JSDoc types and `{@link}` references still keep it.
- TypeScript and JavaScript: a very large file (a committed bundle of tens of
  thousands of lines) no longer takes minutes in the post-rewrite semicolon
  check or in choosing the style of the statement that replaces a discarded
  value. Both now cost a multiple of the file's length instead of growing with
  its square.
- TypeScript and JavaScript: a flag whose key is spelled exactly like the enum member or constant that holds it (`PublicMaps = "PublicMaps"`, the usual PascalCase string-enum style) is no longer left alone in `.tsx` and `.jsx` readers. Before, every such reader (`useFeatureFlagEnabled(Feature.PublicMaps)`) was reported as `other-language` and nothing was rewritten. The reader is now treated as one that reads the key through the declaration, as it already was when the member and the key differ. A file that also reads a flag map by the key (`flags.PublicMaps`) is still reported and its reads kept.
- JavaScript: a JSDoc `@return {boolean}` or `@returns {boolean}` (also `{?boolean}`, `{boolean|undefined}`, `{boolean|null}`) on the function now counts as the `boolean` annotation. A flag read that is one arm of a returned `&&`, `||`, `??` or ternary in such a function folds, where before the whole flag was refused as "neither async nor annotated boolean". A tag naming a Promise, an object or anything else is still not evidence, and a function's tag is never read for a function nested inside it.
- TypeScript: a hook declared `boolean | undefined` (or `boolean | null`), the loading-state shape most flag hooks have, is now accepted as evidence that the read is synchronous, wherever a plain `boolean` return type already was, including a read returned from a `renderHook` callback. Before, one such test refused the flag, component readers included.
- TypeScript: a hook declared `boolean | undefined` (or `boolean | null`) is folded only where its value is used as a condition (`if`, ternary, `!`, `&&`/`||`, `Boolean(x)`, a JSX child); comparing it with `undefined`/`null`, `typeof`, `??` or passing it keeps the flag refused. A test reading such a hook through `renderHook` is folded only when every use of its result is an `expect(result.current)` assertion the folded value satisfies; any other use, or an assertion about the loading state or the removed value, keeps the flag refused and names the test.
- TypeScript and JavaScript: a file that holds a generic tagged template whose type argument is an object, array, function or `typeof` type (`sql<{ value: string }>\`…\``, `sql<string[]>\`…\``, the shape kysely and slonik use) is no longer refused as unparsable. Before, one such file next to a flag read stopped the whole flag with an engine error; now the file is rewritten like any other.

## 2.16.0

### Changed

- The transform engine is now 0.56.0, which carries the Go, TypeScript/JavaScript
  and Ruby changes noted alongside this release.
- Go: a flag is no longer refused when a name an `if`, `switch`, `for` range or
  `select` receive header declares (or a type switch's alias) is stranded and
  the statement declares a name of its own under the same spelling (`v := 3`
  in a nested block, an `else if v := 5`, a function literal's parameter), or
  the type switch's operand has the alias's name (`switch v := v.(type)`). The
  stranded header name becomes `_`; a read, an assignment or a `v, w := …`
  that re-assigns it in the same `select` or type switch clause still keeps it.
- Go: one name of `var gv, ok = pair(4)` that the removal leaves unread now
  becomes `_` (`var _, ok = pair(4)`), as it already did for `gv, ok =
  pair(4)`, when the right side is a single call, receive, map index or type
  assertion.
- Go: a `select` receive variable or type switch alias that a `:=` in the same
  clause names again (`v, err := g()` under `case v := <-ch:`, also with a
  label in front) is no longer counted as a second, new variable, so a removal
  that leaves it read is not refused as an unused local. A `:=` in a nested
  block, or in a clause naming a switch initializer's variable, still declares
  another variable.
- TypeScript and JavaScript: a `|| false` or `&& true` the removal leaves where
  only the truth of the value is read (an `if`, `while`, `do … while` or `for`
  condition, a ternary's condition, the operand of `!`) is now removed at any
  depth: `if (p.live() && (p.paid() || <flag>))` served off becomes
  `if (p.live() && p.paid())`, and `if (a || b || <flag>)` becomes
  `if (a || b)`. A value (`const v = x || <flag>`) keeps the literal.
- Python, Ruby, Java, Kotlin, Swift, PHP, Dart and C#: a flag read written in
  parentheses directly against a keyword (`return(<flag>) ? 1 : 2`) keeps its
  parentheses (`return(true) ? 1 : 2`) instead of being joined to the keyword.
  In TypeScript, JavaScript and Go the constant condition this leaves is
  refused. A Ruby condition
  reduced to a parenthesised `rescue` or modifier (`if (load rescue nil)`)
  keeps its parentheses, and a dead modifier that is the body of a `rescue`
  modifier stays standing rather than leaving the `rescue` alone.

### Fixed

- Ruby: a removal that would leave a `rescue`, `if`, `unless`, `while` or
  `until` modifier, or an `and`, `or` or `not`, outside the parentheses that
  held it is now refused. Unwrapped, `if (load rescue nil) || <flag>` reads
  `if load rescue nil`, which does not parse, and `x = (a if b) && <flag>`
  reads `x = a if b`, which assigns only when `b` holds. A header's whole
  condition is the one place `and`, `or` and `not` mean the same without the
  parentheses (`if a or b`), so those are not refused. A file that also has
  unparenthesised code of the same kind elsewhere (`log if b`) is refused
  whenever such parenthesised code is changed, since the two cannot be told
  apart; the refusal names that line. If a Ruby removal from an earlier
  version already merged, check it for a `rescue`, `if`, `unless`, `while`,
  `until`, `and`, `or` or `not` that lost its parentheses.
- Ruby: a removal that would leave a `rescue` starting a line is now refused.
  Deleting the dead `x = 1 if <flag>` from `x = 1 if <flag> rescue nil` left
  `rescue nil` behind, which Ruby reads as the method's rescue clause, so the
  statements after it ran only when something raised. If a Ruby removal from
  an earlier version already merged, check it for a `rescue` that starts a
  line.
- Every language: a removal that would write a name the code never had, made
  of the code's own words joined end to end, is now refused. A flag read in
  parentheses directly against a keyword (`return(<flag>) or x`,
  `x if(<flag>) && ready?`) could come out with the keyword joined to its
  neighbour (`returnx`, `x ifready?`), which in most languages still parses,
  as a call to a method that does not exist. If a removal from an earlier
  version already merged, check it for a keyword joined to the word after it
  where the flag read was written in parentheses against the keyword.
- TypeScript and JavaScript: a removal that would change a directive is
  refused: a bare string left as the first statement of a function, method or
  file (`"use strict";`, `"use client";`) becomes one, which changes what the
  code does (strict mode makes `this` `undefined` in a plain call), and code
  put ahead of a directive, or deleting it, stops it being one. If a removal
  from an earlier version already merged, check it for a bare string that is
  now the first statement of a function, method or file.
- TypeScript and JavaScript: a removal that would leave a comma with nothing
  before it outside an array (`{ /* note */, other: 2 }`), or a `;` first in an
  object type or interface, is refused instead of proposed: both are syntax
  errors. So is one that would leave an array element behind as a hole
  (`[a, , b]`). If a removal from an earlier version already merged, check it
  for a comma with nothing before it.
- TypeScript and JavaScript: a removal that would leave a conditional
  expression testing `true` or `false`, a `true && …;` or `false || …;`
  statement, or a flag read as a bare `true;` or `false;` statement, is
  refused instead of proposed.
- TypeScript and JavaScript: a hook's dependency array with a hole in it
  (`[a, , b]`) keeps the hole when the flag's literal is left out of it, so
  the array keeps its length. If a removal from an earlier version already
  merged, check it for a dependency array that lost a hole.
- TypeScript and JavaScript: deleting an emptied `useEffect` that became the
  first statement of its component no longer leaves a blank line as the
  component's first line.
- TypeScript and JavaScript: the pass that removes doubled blank lines no
  longer shortens a run of blank lines you wrote beside repeated lines, and
  leaves a very large repetitive file as the removal wrote it instead of
  taking seconds over it.
- TypeScript and JavaScript: deleting a flag-keyed entry followed by a comment
  and then its comma (`'old-key': 1 /* note */,`) takes the comment and the
  comma with it. It used to leave `{ /* note */, other: 2 }`, a syntax error.
- TypeScript and JavaScript: an array hole (`[a, , b]`) beside an element or
  spread the removal deletes stays a hole, so the array keeps its length. If a
  removal from an earlier version already merged, check it for an array that
  lost a hole beside a deleted element.
- TypeScript and JavaScript: a key constant written `const K = 'key' as const`, `('key' as const)`, `'key' satisfies T` or `'key' as const satisfies T` is now resolved like a bare `const K = 'key'`, in the same file and from another file. Before, such a declaration changed nothing and the run reported nothing, while the flag was still read. A constant that wraps the key in another form (`'key' as string`, `'key'!`, doubled parentheses) is now named in the pull request as an unsupported form, and its reads are kept.

## 2.15.0

### Added

- TypeScript: a flag registry written as a plain exported object whose
  property is marked `"key" as const` (`export const Flags = { NewCheckout:
  "new-checkout" as const }`) is now resolved like an `as const` object: reads
  through `Flags.NewCheckout` are folded and the property is kept and reported.
  Inside an `as const` object, a property written `"key" as const` or
  `"key" satisfies T` is accepted as well.
- TypeScript: a flag key held in a class's `static readonly` field
  (`export class FeatureFlags { static readonly NEW_CHECKOUT = "new-checkout" }`,
  read as `client.isEnabled(FeatureFlags.NEW_CHECKOUT)`) is now resolved like a
  key in an `as const` object: its reads are folded and the field is kept and
  reported. A class whose body could change the field (a static block, a
  method, a decorator, `extends`), or a field holding a constructed object, is
  reported with the reason instead of being passed over without a word.

### Changed

- The transform engine is now 0.54.0, which carries the Swift changes noted
  alongside this release.
- The transform engine is now 0.55.0, which carries the Go, TypeScript/JavaScript,
  Swift and Ruby changes noted alongside this release.
- TypeScript: a property of an exported object without `as const` whose value
  is the flag's key is now reported as `enum-unproven`, instead of the run
  saying nothing about the reads through it.
- TypeScript and JavaScript: a React effect (`useEffect`, `useLayoutEffect`,
  `useInsertionEffect`) whose callback the removal left empty is now deleted,
  with the hook's import when nothing else uses it, instead of being left as
  `useEffect(() => {}, [])`. The pull request lists each one.

### Fixed

- Go: when a removal leaves one target of a multi-value assignment unread and the right-hand side is a generic call with explicit type arguments (`v, ok = pair[int](4)`), that target now becomes `_` (`_, ok = pair[int](4)`) like it does for an ordinary call. Before, the unread local made the flag refuse with "neither cleanup could remove it".
- Go: an argument of a folded read that shifts an untyped float constant by a call (`1.0<<n()`, in a parameter typed `uint64`) is no longer kept as `_ = 1.0 << n()`, which does not build; only the call is kept (`_ = n()`).
- Go: a comment between the arguments of a folded read that stood alone on its line is kept above the kept `_ = …` lines instead of being lost with the read.
- Go: a conversion chain over types your file declares from a predeclared type (`string(Key(ID(raw)))` with `type ID string`, `type Key ID`) is no longer kept as `_ = string(Key(ID(raw)))`; a conversion runs no code. A type declared in another file of the package, or a name that is also a function or declared twice, keeps the call.
- Go: a web or script source file whose name merely starts a word with `.work` (`foo.worker.js`, `ci.workflow.yml`) is no longer taken for a Go workspace file, so one that does not parse no longer makes every cross-module Go lookup in the repository come back unknown (and refuse flags it could have removed).
- Go: when a fold leaves every clause of a `select` returning, the statement after the `select` is now deleted as unreachable, with or without a `default` clause. Before, a lone `case <-ch: if <read> { return a }` followed by `return b` kept `return b`, which `go build` accepts and `go vet` reports as unreachable code. A `select` with a `break`, an empty clause, or a clause that can fall out keeps its tail.
- Python: a read whose key constant is imported from another module is now folded even when the branch it decides also names that constant, for example `raise RuntimeError('turn on ' + FLAG)` in an `if not client.variation(FLAG, ...)` guard. When the fold deletes that branch the constant goes with it. When the fold keeps it, the read folds and the declaration and import stay. A constant another file assigns, a mention outside the branches, an `elif` read and an aliased import named in the branch still leave the file as it was.
- Ruby: deleting an emptied guard method no longer leaves a useless access
  modifier behind. A `private` or `protected` now goes when only the deleted
  method, comment lines or a `class << self` body follow it before the next
  modifier, and a `public` that no longer follows any non-public section goes
  with it. A modifier with a comment directly above it still stays.
- Ruby: an identity operand a fold leaves (`|| false`, `&& true`) is now dropped wherever only the truth of the value is read, however deep the parentheses and `&&`/`||` go. `return 0 if blank? || (!collab? && (bears? || read))` becomes `... (bears?))` for a removal at `false`, where it used to keep `|| false`. In a value position (an assignment, an argument, a comparison, a method's last line) the literal is still kept, because there `nil || false` is not `nil`.
- Swift: a flag read folded into `true ?? false` or `true as? Bool ?? false` now becomes `true`, so the enclosing `if` folds too instead of staying behind with a compiler warning ("right side is never used"). `<literal> as Bool` and `as! Bool` also drop the cast. `x ?? true`, a bare `true as? Bool` (an optional), casts to other types and anything next to an operator your code declares itself are left as they were.
- Swift: a flag read on the right of a comparison followed by `||` or `&&` (`a == b || flagOn`, `x < y && flagOff`) is now folded on its own. Before, the read was taken as part of the comparison's right-hand side, so `a == b || <read>` became `a == true` instead of `true`, which changes behaviour when `a` and `b` are `Bool` and fails to compile otherwise. The same applies to `!=`, `<`, `>=`, `??` and the other binary operators. A read next to an operator your code declares itself (`x <~ a || read`) is folded but its `||`/`&&` is kept, because that operator's precedence group decides what the `||` belongs to. If you merged a Swift removal made by an earlier version, check any comparison it left next to `||` or `&&` for a `== true` or `== false` that used to be a whole condition.
- Swift: a custom prefix operator applied to a read (`√read`, or `!!read`, which Swift reads as one operator) now keeps the operator around the folded literal. `!!read` used to be left in place.
- Swift: a local declared with a type and `nil` (`let x: Foo = nil`, with `Foo` your own `ExpressibleByNilLiteral` type) that the fold leaves unread is now kept, as every other typed local is. It used to be deleted, which skipped the `init(nilLiteral:)` of a type that declares one.
- Swift: a flag read that is one member of a tuple (`let t = (client.boolVariation(...), y)`, `return (read, y)`, `chk(1, (a: read, b: y))`, or the read in second position) no longer turns the whole tuple into the literal. Before, the other members were dropped and the type changed from `(Bool, Bool)` to `Bool`, so the result did not compile. Only a parenthesised single value, `(read)`, is unwrapped now. If you merged a Swift removal from an earlier release, check it for a tuple that became a bare `true` or `false`.
- TypeScript and JavaScript: a function wrapper whose test changes what the
  wrapper's client answers through a route the run did not see now refuses the
  flag instead of leaving that test failing. The routes are a setup file your
  Jest or Vitest configuration names, a test utility that spells the flag's key
  while initialising the client, the client package loaded with `import()` or
  `require()` inside a test, an in-repo `getClient()` that returns a `let` a
  setter assigns or reads a React context, and a client declared as
  `globalThis.__flags ?? fallback`. If you merged a removal made by an earlier version where a setup file, test utility or in-repo client getter reached the flag client, run those tests.
- TypeScript and JavaScript: an object or array literal the removal emptied
  is written `{}` or `[]`. Deleting the only flag-keyed entry of a multi-line
  object used to leave `{` and `};` on two lines, which `prettier --check`
  rejects.
- TypeScript and JavaScript: a branch kept by the removal is no longer left
  wrapped in a bare `{ … }` block when both branches declare the same name
  inside a callback (`const err` in each branch's closure, say). Only a name the
  branch declares at its own level can collide once its braces go.
- TypeScript and JavaScript: a kept branch whose first statement is a string
  (`"use strict";`, say) keeps its braces. Spliced into the start of a function,
  the string would have become that function's directive and switched it to
  strict mode, which changes what the code does. If you merged a TypeScript or JavaScript removal made by an earlier version, check the functions it changed for a string statement that is now their first line.
- TypeScript and JavaScript: a flag read in parentheses compared to `true` or
  `false` (`if ((await client.boolVariation(...)) === false)`) is now folded and
  its `if` removed. It used to be left as `(true) === false`, which `tsc`
  rejects. The same goes for `await (read)` and for a condition like
  `x > 1 && (read)`.
- TypeScript and JavaScript: a read written directly against a keyword, as in
  `return(client.boolVariation(...)) ? 1 : 2`, used to come out as `return1`,
  which parses but names nothing. The literal now stays in its parentheses
  there (`return(true) ? 1 : 2`), and a rewrite that would join two words
  anyway is refused instead of written. If you merged a TypeScript or JavaScript removal made by an earlier version, run `tsc` (or your linter's `no-undef`) on the files it changed.
- TypeScript and JavaScript: a state setter whose only reads the removal
  deleted is dropped from its destructuring, so
  `const [count, setCount] = useState(0)` becomes `const [count] = useState(0)`
  instead of failing `no-unused-vars`. This covers the last element of an
  array pattern whose value is an array literal or a call of `useState`,
  `useReducer`, `useTransition`, `useOptimistic` or `useActionState` imported
  from React or Preact. Anything else that is destructured, such as a
  generator, is left as it is, since reading fewer elements from it could
  change what runs.

## 2.14.0

### Added

- Python: a flag key held by a plain class (`class Flags: NEW_CHECKOUT = "new-checkout"`) and read as `Flags.NEW_CHECKOUT` is now folded, in the class's own file and through `from pkg.flags import Flags` (or `as F`, `import pkg.flags`, `from pkg import flags`), like an enum member's read. Python lets any code assign to a class, so the entry is proven by the whole checkout: a store to the class, `setattr`, a `mock.patch` of it, or the class handed to other code refuses the entry and says where. A class that cannot be proven (a base, a decorator, a method, a computed value) is now reported as `enum-unproven` at the member instead of leaving only the generic "still references the flag" warning. A subclass of the class, a store to an attribute of one of its members' names through any object, or the class's name written as a string (outside a plain `__all__` list) refuses the entry too. A class or module reached through a name computed at run time (`getattr(mod, name)`) cannot be seen.
- Ruby: a Rails callback guard that the fold empties is now cleaned up. A method left as a bare `return` becomes an empty method, and an empty method named by a `before_action` is deleted together with its callback(s), listed in the pull request as a callback guard method. It is kept when the name is spelled anywhere else in the checkout (a subclass's `skip_before_action`, `send(:name)`, a string or a comment), when a callback names another symbol too or sits outside the class body, or when a comment sits in or above it. Only a guard in a `private` or `protected` section is deleted (a public one keeps its method and loses only the bare `return`), and only when every callback naming it carries no option but `only`, `except`, `prepend` or a symbol `if:`/`unless:`; an access modifier left with nothing under it goes with the method. A guard reached only through a computed name (`send("ensure_#{name}")`) cannot be seen, so check for one before merging.

### Changed

- The transform engine is now 0.53.0, which carries the Go and Swift changes
  noted alongside this release.
- Go: a read that is a whole statement and has a receiver or argument that calls something (`getClient().BoolVariation("KEY", buildCtx(u), false)` on its own line) is now replaced by just those calls, kept as `_ = getClient()` and `_ = buildCtx(u)` in the order Go ran them, instead of refusing the flag.
- Go: `context.Background()` and `context.TODO()` (with `context` the standard library's) and a one-argument conversion to a predeclared type (`string(id)`, `int64(limit)`) among a folded read's arguments no longer leave an `_ = …` line behind. A type name your package declares itself is still a call.
- Go: the pull request lists a receiver or argument of a folded read that was kept as `_ = …` in its own note, which says it was part of the removed read, instead of describing it as a variable the read last used. The `side-effect-free-calls` section now names the functions a Go codebase usually needs to list (`Context`, `WithContext`, `New`).
- Go: a type assertion among a read's arguments (`x.(T)`) is kept as `_ = x.(T)`, since it panics when it fails, in both the single-value and the `(bool, error)` fold. An index expression is still dropped with the read.
- Go: whether `len`, `string`, `context.Background()` and the like mean what Go predeclares is now decided by where the file spells the name, not by a list of declaration forms, so a type-switch alias (`switch context := v.(type)`) or any other binding can no longer make a real call look inert.
- Go: a `(bool, error)` read whose arguments receive from a channel is folded with the receive kept, and one whose arguments do no work (an index, a function literal that is not called) with those dropped, the same as any other read. Before, either refused the flag.

### Fixed

- Go: a read whose last argument spreads a call (`client.Enabled("key", opts()...)`) kept `_ = opts()...`, which is not Go, and the run ended in an engine error that blamed your file. It keeps `_ = opts()`. Any kept line that could not be parsed now refuses the flag with a message naming that, instead of reaching the engine.
- TypeScript and JavaScript: deleting a statement from between two blank lines (a `const` the removal left unread, say) no longer leaves both: the run is shortened to the longest the file had there, so a file that passed `prettier --check` still does. If you merged a TypeScript or JavaScript removal made by an earlier version, `prettier --write` the files it changed.
- TypeScript and JavaScript: a top-level function wrapper whose call is a Promise of the read is now removed like a synchronous one: one returning `Promise<boolean>` (or no written type) over a read that keeps its Promise, and an `async` one that returns or awaits the read. Awaited calls fold to the value, other calls become `Promise.resolve(<value>)`, and its own tests go with it. Before, the read inside it was folded while the wrapper and its callers stayed, and its own test failed for the value the flag no longer serves. If you merged a TypeScript or JavaScript removal made by an earlier version where a function returning a Promise read the removed flag, run that function's tests.
- TypeScript and JavaScript: more ways a test changes the client a function wrapper reads now refuse the flag instead of leaving that test failing. A read through a React hook (`useFeatureIsOn`, `useLDClient`, `usePostHog`, an in-repo `useFlags()`) is always one, whoever renders the provider. So is a test file using what it imports from the client's package for anything but a read (`new GrowthBook(...)`, `<GrowthBookProvider>`, `<LDProvider>`, a cast or an alias such as `const ph = posthog`), an assignment, spy or `jest.replaceProperty` through any name initialised from the package's binding, and a client imported through a bare specifier that a bundler alias or workspace package may map into your repository (a `vite.config` alias of `@lib/client`, say). If you merged a removal made by an earlier version where a test rendered the client's provider, stubbed the client package or reached it through an alias, run that test.
- TypeScript and JavaScript: a fenced code block, an inline code span or the frontmatter of an `.mdx` document no longer counts as code. A JSON sample holding `"from": { … }` used to keep every keyless function wrapper in the repository partial, and key constants with it. The document's top-level `import` and `export` lines still count.
- TypeScript and JavaScript: a wrapper call alone in parentheses and compared with a literal (`(isFooEnabled(c)) === true`, `(await isFooEnabled(c)) === false`) now folds to the comparison's value. Before, it became `(true) === false`, which `tsc` rejects. If you merged a removal made by an earlier version, run `tsc` on the files it changed.
- Go: a variable whose value does no work (`&Options{…}`, `string(id)`,
  `int64(n)`, `len(items)`) is deleted with the branch that read it instead of
  being kept as `_ = …`, unless the file or its package declares its own
  `len`, `max`, `string` or the like.
- Go: a variable left only written to once the flag's branch is gone is
  removed with its writes: one target of `x, err = load()` (which becomes
  `_, err = load()`, where the flag used to be refused), `x++`, `x += v`, and a
  field of a struct value. A counter only a flagged log printed no longer
  stays behind for a linter to reject.
- Go: an `else` the removal left empty is deleted, and so is an `if` or a
  trailing `else if` it left empty when the condition does no work.
- Swift files that use `x as? T ?? d` (an optional cast followed by `??`, such as `let v = json["k"] as? Bool ?? false`) are no longer skipped as unparsable, so flag reads in them are removed. When such a file was the only Swift file in a run, the run used to end in an engine error.

## 2.13.1

### Added

- TypeScript: a plain function wrapper's own unit test (it calls the wrapper with arguments built from literals and fakes, and asserts only about its result or the fake) is deleted with the wrapper and listed in the pull request, instead of being left as `expect(true).toBe(false)`. In plain JavaScript the same test is still refused earlier, while the tool works out whether the read returns a Promise.
- TypeScript and JavaScript: an `it.each([true, false])` / `test.each` own test over literal rows counts as a wrapper's own test, for a function, a class method or a factory member.

### Changed

- The pull request lists an assertion the removal made trivially true, and deleted, under its own heading instead of among the deleted mock lines.
- The bundled engine moved to 0.52.0, with the Swift grammar it parses with.
- A TypeScript or JavaScript flag read returned from a wrapper function (`return client.isOn("key")`, `const on = useFlag("key"); return on`) now folds on evidence that the read is synchronous, instead of on a proof that every caller in the repository only tests the result. The evidence is a known synchronous SDK accessor imported from its package, a call that reaches a declaration annotated `boolean`, or a wrapper that declares its own return type as `boolean` or another primitive type. The known accessors are GrowthBook's `useFeatureIsOn`/`useFeatureValue`/`isOn`, PostHog's `useFeatureFlagEnabled` and `posthog.isFeatureEnabled`/`getFeatureFlag`, Unleash's `useFlag`/`useVariant`, LaunchDarkly's browser `useFlags`/`variation`, Flagsmith's `hasFeature`/`getValue` and Featureflip's React hooks, at the versions the README lists, and only when nothing in the repository may put another module under the package's name (a workspace package named like it, `overrides`/`resolutions`, a `browser` field, a path alias or extra module directories). Without evidence, only a wrapper private to its file, whose every caller there only tests the result, folds. Anything else keeps the read and refuses the flag with how to unblock it: declare the wrapper's return type (`: boolean`), or read the flag through a known synchronous SDK accessor.
- A function in the repository that stands in for the accessor without a declared return type, such as a test fake `(key, fallback) => fallback`, cannot be shown to be synchronous, so a read it may answer is now refused. Declare its return type as `boolean`, or the wrapper's, to unblock the flag.

### Fixed

- Go: removing or adding a line inside a run of consecutive statements with aligned trailing `//` comments no longer leaves the rest of the run in the old column. The comments of the run the edit touched are realigned the way `gofmt` aligns them, so `gofmt -l` stays clean; runs the edit did not touch, and files that were not `gofmt`-formatted to begin with, are left as they were. If you merged a Go removal made by an earlier version, run `gofmt -l` on the files it changed.
- TypeScript and JavaScript: a test that drives a wrapper with a value it chose and cannot be deleted with it now refuses the flag. That covers a test that asserts more than the wrapper forwards, shares a fake through a hook, compares against a snapshot, is focused (`fit`, `it.only`, `fdescribe`), or is the only test in a file that keeps other statements. It also covers a function wrapper whose read the run cannot prove goes through a module-level client (`client.isEnabled`, `(client ?? fallback).isEnabled`, `pick(ctx).isEnabled`, `this.client.isEnabled`), when a test reaches it other than by a plain call (`[fake].map(isFoo)`, `isFoo.call(null, fake)`, `const check = isFoo`), through a barrel (`export * from`, `export { isFoo } from`, `module.exports = require(...)`), through `require` in any form (`require("./flags").isFoo`, a renamed destructuring, `jest.requireActual`), through any other mention of its module's path in a test file (`import a = require(...)`, `import("./flags")`, a path handed to a helper), or through a re-export under another name. A client imported from a module counts as module-level only when that module declares it `const` (a function or a class too); an `export let` with a setter does not. A client imported from an npm package (`import posthog from "posthog-js"`) counts as module-level unless a test can change it through something in the repository: a module mock of the package, a `__mocks__/<package>` file, a runner `automock` or alias naming it, a spy or assignment on it, or a test calling anything else it exports (`posthog.init(...)`). And a production file that hands such a wrapper on as a value (`export const on = isFoo`, `{ isFoo }`, `[isFoo]`, an argument) refuses too, since a test may call it from there; exporting it under its own name (`module.exports = { isFoo }`, `exports.isFoo = isFoo`) does not. Before, the wrapper's read was folded under such a test, and the test failed for the value the flag no longer serves. If you merged a removal made by an earlier version where a test called a removed flag's wrapper with a value it chose, run that test. A skipped own test (`it.skip`, `xit`, `describe.skip`, `xdescribe`) is deleted, since it never runs, and a test file left with only types and `export {};` goes with it. `vi.mocked(isFoo).mock…`, `typeof isFoo` and `expect(isFoo).toBeDefined()` do not refuse.
- Swift files that use the empty tuple `()` as a value (`completion(.success(()))`, `continuation.resume(returning: ())`, `log(payload: ())`, `(1, ())`) are no longer skipped as unparsable, so flag reads in them are removed. When such a file was the only Swift file in a run, the run used to end in an engine error.
- Since 2.13.0, a flag read returned from a hook in a file named after it (`hooks/useFoo.ts` exporting `useFoo`) was refused with "its name appears in a string", and one `import()` with a computed specifier anywhere in the sources (for example `await import(pathToFileURL(file).href)` in a test) refused every flag read returned from a wrapper. Neither matters any more: a GrowthBook or PostHog hook read folds on its own.
- A Vitest typed mock path (`vi.mock(import("./hooks/useFoo"), factory)`) no longer refuses a hook's flag.
- A flag read returned from an exported wrapper could fold even though a test or loader reached the wrapper without naming it (`jest.requireActual`, `vi.importActual`, a `vi.mock` factory's `importOriginal`, `import.meta.glob`, `require.context`, `createRequire`, an aliased `require`, a bare specifier under a `tsconfig` `baseUrl`, a barrel that re-exports it) and used its result as a Promise. An exported wrapper with no evidence that its read is synchronous now keeps the read and refuses the flag. If you merged a removal from an earlier version where a test reached a wrapper this way, check that test.
- A function declared `: boolean` that returned an un-awaited read of an accessor declared async elsewhere in the repository (`function isOn(): boolean { return client.isOn("key") }` with an `async isOn` on a class) folded to a bare literal; the async declaration now keeps the read whatever the wrapper declares, as it already did for a `const` declared with a function type. If you merged a removal made by an earlier version where such a wrapper's result was awaited or chained, check that caller.
- A file whose CommonJS export sits behind a `typeof module` guard (UMD), or that an HTML `<script src>` loads, was read as a module, so a read returned from one of its top-level functions could fold although other scripts can call that function as a global. Such a file is now a classic script and the read is kept. If you merged a removal made by an earlier version in such a file, check the scripts that call its functions.
- **TypeScript / JavaScript:** a module-private function the flag removal left unused is deleted instead of failing ESLint's `no-unused-vars`. This covers a `function`, `async function` or `function*` declaration, or a `const`, `let` or `var` holding an arrow function, a function expression or a generator, declared at the top level of an ES module and not exported. Typical cases are a context builder passed beside the key (`boolVariation("key", contextFor(user), false)`) and a redux-saga helper passed with the key (`call(isEnabled, "key")`, `select(selectFlag, "key")`). A `/** … */` comment directly above goes with the function; any other comment between the statement before it and the function, such as `// @ts-expect-error` or `/* istanbul ignore next */`, keeps it, across blank lines and including one trailing the statement above. Whatever the deletion leaves unused (a helper only it called, an import only it used) goes in turn. A function that anything else in its file still names, including a string, a comment, a type or a JSX element, is kept. So is every function in a script, in a CommonJS file, in a JSX file not proven to use the automatic runtime, and in a repository that uses rewire. The pull request names each function deleted. If you merged a TypeScript or JavaScript removal made by an earlier version, run ESLint on the files it changed: a private function it left unused fails `no-unused-vars`.
- **TypeScript / JavaScript:** a top-level `const` whose value starts with `function`, `class` or `{` (`const helper = function () { … }.bind(null)`) and that the flag removal left unused is now kept as a parenthesised call (`(function () { … }.bind(null));`) rather than written as a statement that does not parse. When the statement above does not end in a semicolon (one inside a comment does not count), the declaration is kept instead, and the same goes for any other value starting with `(`, `[` or a backtick, such as an immediately invoked function.
- **TypeScript / JavaScript:** in a repository that uses rewire (babel-plugin-rewire's API called in a source file, the `rewire` or `babel-plugin-rewire` package loaded or listed as a dependency, or `rewire` named in a Babel config), top-level bindings the flag removal left unused are kept, since another file can read them by name.

## 2.13.0

### Added

- TypeScript and JavaScript: a factory member's getter that returns `instance ?? fallback` over a private, reassigned `let` is followed, so its calls are inlined.
- TypeScript and JavaScript: a test that replaces the getter with a module mock handing the member a `mocks.isFoo` reference, and `vi.mocked(getFlags().isFoo).mockResolvedValue(...)`, are resolved as stubs of the member.
- TypeScript and JavaScript: a test whose only subject is a removed wrapper member, called on an object the test builds itself with an injected fake, is deleted with the member and listed in the pull request. A test that asserts anything else still keeps the member.
- A `name{prop}` accessor (`useFlag{key}`) now also folds a read that is not awaited, such as a React hook taking an options object (`useFlag({ key: "old-checkout" })`). It folds only when something shows the read is synchronous: a hook-shaped name (`useFlag`), a receiver whose declared type gives it a `boolean` return, or a read returned from a function annotated `boolean`. Any other un-awaited property-keyed read, such as one returned from an unannotated wrapper, is left as it was and listed. Where a Promise is expected the read becomes `Promise.resolve(<value>)`, and the flag is refused where the result is used as a Promise or an object. Only a string-literal key folds this way; a constant or enum member is still left and reported.

### Changed

- The bundled engine moved to 0.51.0. In Go, a local that a removed branch only assigned (`var groups T`, then `groups = groupsFor(org)` in the deleted branch) is now removed with it instead of the flag being refused.
- TypeScript and JavaScript: when deleting tests leaves a `describe` with no test, the `describe` is deleted too when it holds only imports, hooks, module mocks and call-free declarations, and a test file left with only that and no export is deleted; the pull request lists each. Anything this cannot name (loops, computed titles, helper calls) keeps the test.
- TypeScript and JavaScript: a mock reference need not be named for the member (`const mockIsFoo = vi.fn()`); the file is left alone when the reference is used in any way the run cannot decide.
- A React hook's dependency array no longer keeps the literal a fold wrote into it: `useEffect(fn, [isEnabled, id])` becomes `[id]` rather than `[true, id]`, and `[isEnabled]` becomes `[]`. This applies only to the dependency argument of `useEffect`, `useLayoutEffect`, `useInsertionEffect`, `useMemo`, `useCallback` and `useImperativeHandle` imported from `react`, `preact/hooks` or `preact/compat` (named, aliased, or as a member of the namespace or default import) and bound nowhere else in the file. A function of the same name from another module, a local function or parameter, or a member of another object is left alone. Only a literal the run wrote is dropped, and only from a one-line array with no comment.
- A redux-saga `yield call(accessor, KEY)` now folds to the bare literal instead of `yield true`, so `const on = yield call(...)` becomes `true`, an `if (yield call(...))` collapses, and the code that used `on` folds too. This is done only for a saga defined and driven in the same module and not exported: a `function*` (or a `const` bound to one) whose every reference is the generator argument of `fork`, `spawn`, `call`, `takeEvery`, `takeLatest`, `takeLeading`, `throttle`, `debounce`, `retry` or `runSaga` (or of `.run(...)` on a `createSagaMiddleware()` const), or an anonymous generator passed to one of them. An exported saga keeps `yield <literal>`, because another file could iterate it. Under `typed-redux-saga`, `yield* call(accessor, KEY)` folds the same way.

### Fixed

- Go: a local declared with `var` and then set by a plain assignment (`var groups T`, then `groups = groupsFor(org)`) whose only read was in the branch a removal deletes is now cleaned up instead of the flag being refused. The assignment becomes `_ = groupsFor(org)`, so the call still runs (an assignment that calls nothing is deleted), and the declaration goes. This also covers the error check's `else { groups = … }` that the two-value fold keeps.
- Go: when your package declares its own `len`, `cap`, `min`, `max`, `real`, `imag` or `complex` (for example a `func max(…)` in another file of the package), a call of it among a flag read's arguments is now kept as `_ = max(xs)` when the read is removed, like any other call, instead of being dropped as if it were the builtin.
- Go: folding a flag read no longer drops a receiver or argument that calls something. `getClient().BoolVariation("KEY", buildCtx(u), false)` used to become the bare literal, so `getClient()` and `buildCtx(u)` stopped running. Each is now kept as `_ = getClient()` and `_ = buildCtx(u)` on the lines before the statement, in the order Go evaluates them, and listed with the other discarded calls in the pull request. Where the calls cannot be moved ahead of the statement without changing what runs (an `else if`, a `case` value, a loop header, the condition of an `if`/`switch` with an initializer, the right of `&&`/`||`, after another call in the same statement, package level), the flag is refused with the reason. A receiver read through fields (`s.client.BoolVariation(…)`) folds as before. If you merged a removal made by an earlier version where the read's receiver or arguments called a function, check that statement: those calls stopped running.
- TypeScript and JavaScript: a type-only re-export (`export type { T } from`) and a file this parser cannot read that never names the factory no longer keep a factory member.
- TypeScript and JavaScript: two tests that each declare their own `const flags = new Flags(...)` no longer lose the receiver proof for both.
- A very long string literal in TypeScript or JavaScript (a data URL, a minified blob, a string with a newline or a NUL) no longer aborts the whole flag with `File name too long`. A string no file can be named by is treated as a specifier that resolves to nothing, exactly like any other, so the reads beside it fold or are refused for their usual reason.
- An un-awaited read of an accessor that is, or may be, async (an `async` method, a function returning a `Promise`) used directly in a condition (`if (svc.getFlag(...))`, `!read`, `read && x`) is no longer folded to the flag's value. A Promise is always truthy, so the fold changed which branch the code took. The flag is now refused with the reason named. If you merged a removal made by an earlier version where an un-awaited read of an async accessor sat in a condition, check that condition.
- The same applies when the receiver's declared type may return a Promise without being one: a union (`boolean | Promise<boolean>`), an overload set with a Promise overload, or an alias such as `MaybePromise<boolean>`. A read through such a type in a condition is no longer folded.
- A key holder (`export const featureX = new Feature('key', false)`) is now kept when a file can change its class's prototype in ways the earlier check did not see: a module enumerated (`Object.values(ns)`, `require("./feature")` handed on, `import("./feature").then(…)`, `import m = require(…)`, `export * as ns` re-exported) when that module exports the class or re-exports it, `import.meta.glob` / `require.context` over a module of the class, `eval` in any spelling and `Function(s)` in any file, `Reflect.get(x, "constructor")` and string-keyed reflection (`Object["defineProperty"](…)`), a key fixed to `constructor`, `prototype` or `__proto__` by a constant or a union type, a reflection function exported under another name (`export const def = Object.defineProperty`), `m.default.prototype`, and `export default /* comment */ Feature`. A module that only mentions the class as a type, an asset or data file, and a lazy route that does not export the class keep nothing. A computed member read whose key the file does not fix is still not followed. Each holder kept this way is listed at the first line that can reach the prototype.
- A TypeScript or JavaScript read is no longer left whole when its key constant is also named in the branch the fold decides (`if (!client.boolVariation(FLAG, ctx, false)) { throw new Error("turn on " + FLAG) }`). Under the treatment that deletes the branch the mention goes with it and the declaration is removed; under the other the read folds and the declaration stays. This holds for a constant declared in the same file or imported from another. A Python read in that shape now folds when the branch is deleted (same file only); when the branch is kept it is still left whole.
- An un-awaited read returned from an unannotated TypeScript or JavaScript function (`return svc.getFlag("key")`) was folded to a bare `return true` even when some caller used the result as a Promise (`isRbac(svc).then(...)`, `await isRbac(svc)`, a chain through a second function, a default import, a renamed import, a class field arrow, a template file), which throws at run time. It now folds only when the function has a name and every reference to that name and its aliases in the repository is a call whose result is only tested or discarded (an `if`, a ternary, `!`, `&&`, a comparison with `true`, a statement, JSX `cond && <A/>`, or a return from another function that meets the same rule). Any other use, an anonymous function, an unparseable file or a `.vue`/`.svelte`/`.astro`/`.mdx` file that names the function keeps the read and refuses the flag with the location. If you merged a removal made by an earlier version where a function returned such a read and some caller chained on its result, check that caller.
- The same check fails closed on a use it cannot see: a function that is default-exported in any form, a module taken as a whole (namespace import, `require()` bound to a name, `import()`, `export * as`) and used as anything but `ns.member(...)`, or a rename through a specifier that cannot be resolved (a missing relative path, a workspace package, a path alias) keeps the read and refuses the flag.
- The check is narrower still: only a plain function (a declaration, or a function or arrow bound to a `const`) folds. A returned read in a class method, an object method or a class field keeps the read, as does a function whose name appears in a string anywhere in the sources or whose module is loaded by a computed `require(...)`. A `boolean`-annotated declaration elsewhere in the repository no longer vouches for a call that does not reach it.
- A `boolean`-annotated declaration vouches for a call only when the call resolves to it (declared in the same file, or imported through a relative path), a barrel that re-exports the module (`export * from`) counts as the module when imported as a namespace, and a top-level function of a classic script (no imports or exports) keeps the read.
- A `yield* call(accessor, KEY)` read no longer becomes `yield* true` (also with a cast, parentheses or `!` around it), which throws when the saga runs. Outside `typed-redux-saga`, or in a typed saga that is not defined and driven in one module, the run now refuses the file by name. If you merged a removal made by an earlier version that turned a `yield* call(...)` read into `yield* true`, check that line.
- A comment that names a deleted key constant is kept where the same name is bound a second time in the declaring file, and where a namespace local holding the constants' module is incremented (`flags++`), because the comment may mean the other binding.

## 2.12.0

### Added

- Go: when the flag catalog's default for the removed flag is the branch being removed, the pull request names the catalog entry and lists each table row that never set the flag as a test that relied on the default. A row whose name says it is about the flag in the removed state is deleted, as for TypeScript tests.
- Go: a typed flag handle handed to a local closure that only forwards it to an accessor (`boolFlag := func(f featureflags.BoolFlag) bool { return flags.BoolFlag(ctx, f) }`, then `boolFlag(featureflags.X)`) is now folded as the accessor call the closure stands for, and the closure is deleted once nothing else calls it. A closure that is reassigned, handed on, called under `go` or `defer`, does more than the one call, or reads a name that means something else at the call is left as it was, with the handle kept.
- Go: `test-setters` now recognises setters keyed by a flag handle. An override that takes the handle (`pkg.OverrideBoolFlag(pkg.X, true)`) and LaunchDarkly test data keyed by the handle's key (`td.Update(td.Flag(pkg.X.Key()).VariationForAll(true))`, with `td` proven to be `ldtestdata.DataSource()`) are deleted, or their test is, by the same value rules as a constant-keyed setter, and the handle declaration goes with them. Overrides in a program of your repository are recognised too; one that pins the removed value outside a test keeps the handle.
- TypeScript/JavaScript: an accessor can name the property of its object argument that holds the key, `getFlag{key}` in the `accessors` input, so `await getFlag({ organization, key: Flags.OLD, defaultValue: false })` folds to the flag's value. The key can be a string literal, a constant, or an enum member or `as const` property. Only an awaited read folds, and the object's other values must be literals or plain names (or objects and arrays of those): a call whose object has member access, an operator, a call, a spread, a computed name, or a second property named like the key is left whole.

### Changed

- Go: a call of a typed flag handle's `Fallback()` method (the constructor's default) is now reported as `handle-fallback` instead of `not-a-read`. It is still not folded: the default is not the flag's value, and nothing proves from your code which field the method returns. The handle is kept.
- Go: a closure whose last call a removal folds away is now deleted outright instead of being left as `_ = func(...) {...}`. A file that also mentions the handle some other way the tool keeps it for (`X.Fallback()`, a registry) is no longer half rewritten: the forwarding closure is left as you wrote it.
- Go: an override of the removed value that stays in your program or helpers (for example `if *forceOff { OverrideBoolFlag(X, false) }`) is listed in the pull request as an override that no longer has an effect, because every read of the flag now returns the kept value.
- Go: the fold of a read that returns `(bool, error)` and is followed by `if err != nil { … }` now takes three more shapes. An `err` declared earlier in the function (`o, err := lookup(…)`, then `on, err := read(…)`) is reused, as long as the earlier `err` is read somewhere and nothing can observe the value the read would have left in it. A call among the read's arguments is kept as `_ = call` on the line before, so its side effects still happen. An `else` on the error check, made of plain statements, is replaced by those statements.
- Go: a two-value read the fold still leaves is now refused with the reason it was left (an argument that can do work, an `err` used again, a loop), instead of the generic "several values" message.
- TypeScript/JavaScript: a flag whose read returns an object (a hook returning a tri-state `{ status }`, read as `useFeatureFlag(KEY).status === "enabled"`) is still refused, but the reason now says its result is used as an object, not a boolean, instead of that it "may be a Promise". Reads used as a Promise keep the Promise wording.

### Fixed

- Go: deleting a test setter no longer leaves an empty `if tt.enable {` behind. The `if` goes with the setter when nothing else is in it.
- Go: a flag read is now folded when its key constant is also named inside a branch of the same `if`, typically the message of the off path (`errors.New("turn on " + FlagKey + " in Settings")`). The file used to be reported as still referencing the flag and left whole. When the fold deletes that branch the mention goes with it and the declaration is removed if nothing else uses it; when the fold keeps the branch, the read still folds and the declaration stays because the branch still names it. This holds for a constant declared in another package, and for test files. A mention anywhere else in the file still leaves the file untouched.
- Go 1.26 `new(<expression>)` (`new(int32(101))`, `new(cfg.Timeout)`, `new("x")`) no longer makes a file unparsable, so flag reads in such files can be removed.
- A JavaScript or TypeScript doc comment that names a flag's key constant in its prose and also carries a tag such as `@returns {boolean}` or `@param {boolean} x - the flag` no longer makes the constant's import stay and the flag be refused. Only a tag's type, name or reference (`{typeof KEY}`, `{@link KEY}`, `@see KEY`) and an `@example` body count as a use of the constant; the prose and tag descriptions do not.
- JavaScript/TypeScript: a file holding JSX without the automatic runtime no longer keeps the import of a key constant declared in another file once the run has folded its last read. Keeping it refused the whole flag ("a read of a key constant declared in another file was not rewritten"). The JSX factory's import, and every other named import its group shares, are still kept as before.
- JavaScript/TypeScript, `workspace-packages: follow`: a deep import into a workspace package without `exports` (`import { X } from "@acme/shared/src/lib/flags"`) is now followed to the one source file it names, unless a script a module resolver runs (or one it imports) holds a pattern that could redirect the subpath alone (a regex, a `RegExp(...)`, `NormalModuleReplacementPlugin`, a Jest `resolver`). Every such import used to stay `import-unresolved`.
- JavaScript/TypeScript, `workspace-packages: follow`: naming a workspace package in Next.js's `transpilePackages` or `serverExternalPackages`, or in Vite's `optimizeDeps.include`/`exclude`, no longer stops the run following it, when the list is written in place on the exported config and nothing but the tool (or a known plugin wrapper such as `withSerwist`, `withSentryConfig` or the bundle analyzer) can read that config. These lists only say how the package is compiled.
- JavaScript/TypeScript, `workspace-packages: follow`: a Jest `moduleNameMapper` written as an object of plain string keys in `jest.config.js` (or another config script a tool loads by name) no longer stops every workspace package being followed. Each import is checked against its patterns, and only one a pattern matches stays unresolved.
- JavaScript/TypeScript: a bare import the removal leaves behind is now deleted for a workspace package that nothing builds (no build script, Nx project or bundler config) when the import leads to TypeScript source that does nothing on load, as it is for a local module.

## 2.11.0

### Added

- Go: key constants, typed flag handles, keyless wrappers and `test-setters` setters declared in one module of your repository are now followed into the other modules that import it, through a workspace file (`go.work`, or another one `GOWORK` may name, such as `ci.work` or `go.work.ci`) or a `replace` directive that points at a directory of the repository (with no version on its left, or, outside a workspace, the version the same `go.mod` requires). An import is followed only when every way the module builds reads the same directory: without a workspace, where its `go.mod` decides, and in every workspace file of the repository that uses it. A module also required at a version nothing replaces with a directory of the repository, two replacements of the module, one of a version another `go.mod` of the repository may select instead, a replacement outside it, a module path two directories of the repository declare, a `-modfile` alternate that names the module, a `vendor` directory, or two modules that could provide the package keep the read and its declaration, reported as `import-unresolved`.
- TypeScript and JavaScript, opt-in with the new `workspace-packages: follow` input (default `off`): an import of another package of your monorepo by name (`import { FLAG } from "@acme/flags"`) is followed to that package's source, for key constants, enum entries, holders and wrappers. The package must be a member of the importing file's workspace (`workspaces`, `pnpm-workspace.yaml` or `lerna.json`), declared as `workspace:` or as a path to it, and every entry field must lead to one source file, directly or from the package's `tsconfig` `outDir` back to its `rootDir`. Anything less certain stays `import-unresolved`: a version range the registry could satisfy, a mention of the package's name where a module resolver reads its configuration (a bundler or test-runner config, an import map, a Babel or SWC config, `package.json` overrides), a manifest field that could name another entry, or a package a bundler builds whose fields name only build output. A deep import into such a package counts as using every file in it.
- TypeScript and JavaScript: an enum imported by name through a barrel (`export * from "./flags"`) has its reads folded. The entry itself is kept, since the barrel hands the enum on.
- An alias your bundler computes at build time (a variable, a spread, `Object.fromEntries(...)`) is not inspected: if it maps one of your workspace packages to a different implementation than its source, exclude that package from the run.
- Set `workspace-packages: follow` only if no bundler, test runner, Babel plugin or loader in your build maps a workspace package to a different implementation than its source: the Action checks the common places (named configs, literal aliases, loaders) and refuses where it sees one, but it can't see every build.

### Fixed

- Go: a word such as "when" or "every" in a comment of the function that reads a flag no longer hides the read from the check that a removal folded one, which refused the whole flag when its tests set it with a `test-setters` setter or mocked the read.
- TypeScript and JavaScript: with a `key-aliases` spelling that is also the name of the constant or enum member holding it (`IS_X = 'IS_X'`), a `.tsx`, `.jsx` or `.js` file reading it through an imported name (`useFeatureFlag(Flags.IS_X)`, `import { IS_X }`) is now rewritten with the declaration, instead of being reported as a file of another language and left in place. A file that also spells the key where it could be the key itself, such as a string, an object key or a property of a flag map (`flags.IS_X`), is still reported.
- TypeScript and JavaScript: with a `key-aliases` spelling, a file that reads a key constant or enum member and also reads the same key off a flag map by property or destructuring (`flags.IS_X`, `const { IS_X } = flags`) is no longer partly rewritten. Its reads stay, the declarations of the key are kept, and the file is reported, whatever the constant or member is called.
- TypeScript and JavaScript: a `const` that shares your accessor's name but cannot hold a function (`const enabled = opts.enabled !== false`, `const enabled: boolean = …`) no longer makes every read of the flag refuse as possibly async. Every other declaration of the name still counts whatever its value (a `let`, an object property such as `useQuery({ enabled: !!did })`, a class field, an interface property), since a function can be written to it later. For a plain `enabled(…)` call inside the scope of a function or variable of that name declared in the reader's own file, object properties, class members and interface members no longer count; for an imported name they still do, since a module can export an object's member under it (`module.exports = { enabled }`). The refusal now names the first declaration that counts (`src/remote.ts:4`), so you can see what to change.
- TypeScript and JavaScript: every write of your accessor's name (`o.enabled = …`, `exports.enabled = …`, `enabled = …`, `Object.defineProperty(o, 'enabled', …)`) now counts as a declaration too, judged on what it writes, so an accessor made async by a later assignment refuses the flag instead of folding.
- TypeScript and JavaScript: an accessor of your own that returns one of GrowthBook's React hooks (`export const useFeature: GetFeatureValue = (feature) => useFeatureValue(feature.id, feature.defaultValue)`) no longer counts as possibly returning a Promise, so its reads fold instead of the whole flag being refused. This covers `useFeatureIsOn` and `useFeatureValue` imported from `@growthbook/growthbook-react`, whose published types return the flag's value and never a Promise; `useFeature`, which returns a result object, is not covered. In a `.js` file `useFeatureValue`'s fallback must be a literal. Any other call still refuses the flag, as does the hook when a `paths` or `baseUrl` entry of a `tsconfig`/`jsconfig`, or a file named like the package beside the wrapper or above it, could stand in for the package.
- TypeScript and JavaScript: a mock of your accessor made with `fn` or `spyOn` imported from `storybook/test`, `@storybook/test`, `@vitest/spy` or `jest-mock` (`export const useFeature = fn(...).mockName('useFeature')` in a Storybook mock) is a test double, as `vi.fn(...)` already was, and no longer makes the flag refuse as possibly async.
- In TypeScript and JavaScript, a comment that names a key constant imported from another file no longer stops the flag's removal. A JSDoc line such as `/** PASSKEY_ONBOARDING_FEATURE_TOGGLE gates … */` used to keep the constant's import alive after its last read was folded, and the run then refused the whole flag with "a read of a key constant declared in another file was not rewritten". The import now goes with the read. This applies only to plain prose comments. A comment that is a Flow comment type (`/*: … */`, `/*:: … */`, `/*flow-include … */`), or that carries any JSDoc tag other than `@see`, `@deprecated`, `@todo`, `@example`, `@description`, `@remarks`, `@since` or `@author` (for example `@type`, `@param` or `@extends`), still counts as a use, and so does a name inside braces (`{typeof K}`, `{@link K}`). Such a flag is still refused, as before. A comment that says nothing but the deleted constant's name and flag words is removed and listed in the pull request. That happens only in the file that declared the constant and in files that import it by that name and bind the name nowhere else. A constant of the same name in another module, and comments about it, are left alone. A comment that says more is kept.
- TypeScript and JavaScript: one `createRequire` call anywhere in the repository, often in a build or screenshot script, no longer keeps every key constant, enum and key holder in place. A loader made by `createRequire` from the file's own location (`createRequire(import.meta.url)`, or an unshadowed `__filename`) is now read as `require`: called with one plain string (`createRequire(import.meta.url)('esbuild')`) it keeps a declaration only when that string can name the declaring file, and asking it to `resolve` a name loads nothing. A loader called with anything else (`createRequire(import.meta.url)(join(dir, name))`), made from any other base, passed on, exported or written over, or a renamed or re-exported `createRequire`, still keeps them, and the pull request names its file and line.
- TypeScript and JavaScript: prose in an `.mdx` document that quotes code after the word "from" (``from `bg-{color}-600` ``) is no longer read as an import that could load every module, which kept every key constant, enum and key holder in the repository.
- TypeScript and JavaScript: a read of an enum entry off an object that spreads the enum (`ax.features.FollowSort` after `features: { ...Features, enabled }`, including an object a hook such as `useAnalytics()` returns) used to be skipped with nothing said. It is now listed as a refused read at its line, and the enum entry is reported as left in place. The read is not folded. A member of the same name on an unrelated object (`this.props.FollowSort`) is not refused.
- A TypeScript or JavaScript key holder (`export const featureX = new Feature('key', false)`) is no longer kept because the class's name appears only in a string, a comment or JSX text near `defineProperty`, `prototype` or `setPrototypeOf` (a button labelled `'Feature Request'` beside `Object.defineProperty(event, …)` on an unrelated object). The check now reads code: a file whose code names the class next to one of those words still keeps it, and so does code that can change the class's prototype without naming it: a patch of `Object.prototype`, a prototype taken from an instance (`Object.getPrototypeOf(x)`, `x.__proto__`, `x.constructor`) and then changed, reflection reached through another name (`const { defineProperty } = Object`), and `eval` or `Function`.
- When a holder is kept for that reason, the run now says so: the line that reaches the prototype is listed as `unsupported-form`, where before the flag ended with no changes and no reason.

## 2.10.0

### Added

- The new `key-aliases` input lets a removal find a flag whose key your code spells differently from Featureflip, which is the usual state of a codebase moved over from another vendor or an in-house system. Each entry maps a Featureflip key to the code's spelling, such as `experimental-agents=experimental.agents`, `following-v2-enable=following_v2:enable` or `scenes-segmentation-enabled=SCENES_SEGMENTATION_ENABLED`, one per line or comma-separated. The run then searches the code for that spelling: reads, key constants, comments, test titles, registry entries and the report of what is left all use it, and a `.` matches only a `.`. The branch, the check for an existing pull request, `flags`, `ignore`, the API calls and the archive modes keep the Featureflip key, and the pull request body shows both. A malformed entry, a key listed twice, or two flags given one spelling fails the run before it starts (exit 2). A flag whose spelling another token in the code extends (`experimental.agents.beta` beside `experimental.agents`, or `exp` beside an aliased `exp.agents`) is refused with the file and line named, and so is a spelling another flag may share, including one that could be a flag's own key while the project's flag list cannot be read. A spelling that is a plain name (`workspacesEnabled`) has no flag-keyed entries removed; they are listed instead. A key with a `.` or `:` and no alias is still refused, as before.
- TypeScript and JavaScript: a per-flag method on the object a factory function returns (`function buildFlags(client) { return { isFooEnabled(id) { return client.isEnabled('foo', ...); } }; }`) is now a keyless wrapper, when the factory is called once in the repository, to build a module-level instance. Its calls are inlined through a getter that returns the one module-level instance (`getFlags().isFooEnabled(id)`, where `getFlags` returns a `const flags = buildFlags(client)`) and through that `const` itself (`flags.isFooEnabled(id)`), in any file, and the method is deleted once nothing else calls it. Jest and Vitest spies on the getter's object (`vi.spyOn(getFlags(), 'isFooEnabled')`) are resolved like other wrapper stubs. Before this, only the read inside the method was folded, and every caller and spy was left for a person to remove.
- When the method returns the read's Promise, an awaited call folds to the value, an un-awaited one becomes `Promise.resolve(<value>)` so its type does not change, and a spy answering `mockResolvedValue(...)` decides its test the way `mockReturnValue(...)` does for a synchronous wrapper.
- The method is kept, with the reason in the pull request, when one of these objects is used other than as a member's receiver (`Object.keys(getFlags())`, a spread, `const f = getFlags()`, a re-export), when the getter returns anything but that one `const`, when a test mocks the module that builds it, or when the factory is called anywhere else (a test's or helper's `buildFlags(fakeClient)`, a second instance); the pull request names that call. A factory parameter that only the deleted methods read is named in the pull request, so it can be removed with its argument.
- TypeScript and JavaScript: a flag key held in a constructed object, `export const featureJobs = new Feature('jobs_ui', false)`, is now followed when `Feature` is a class of your repository whose constructor only stores its arguments and keeps the key unmodified in a field nothing else writes, and the holder is typed boolean. Reads such as `useFeature(featureJobs)` through an accessor you named fold in every file that imports the holder, and the holder is deleted once every read has folded. A holder whose class cannot be proven, whose default is not a boolean, or that sits under a `@ts-expect-error` comment is kept. Any mention of the holder that is not an accessor's argument (a feature list, `featureJobs.id`, `Object.assign(featureJobs, …)`, `useFeatureGate({ feature: featureJobs })`) keeps the holder and every read of it, and the pull request reports the mention.

### Changed

- Go: a typed flag handle such as `var HeaderFlag = NewBoolFlag("header-v5-write", false)` is now followed when its constructor does more than build the handle, for example registering the flag in a store or a fallback map before returning it, or building it into a local first. The constructor must build a struct declared in your repository that sets every field, the key in exactly one and the others only from `bool` parameters or non-string literals, and either return it directly or keep it in a local that it only reads fields of. Deleting the handle skips the rest of the constructor for that flag only, and the pull request lists each such handle. The handle is kept when it is its constructor's last package-level call (nothing would run the rest of the constructor any more), and the whole removal is refused when anything in the repository still mentions the key, since that code may depend on what the constructor did for it.

### Fixed

- TypeScript and JavaScript: a class's wrapper method called in a test through an instance the test built itself (`new Flags(fakeClient)`), a parameter or a field is no longer inlined. Inlining it turned the test's own check of the method into an assertion that fails (`expect(false).toBe(true)`); the call is now left and reported as `test-double`, and the method kept. If you merged a removal that changed such a test, check that its assertions still pass for the value the flag keeps.
- TypeScript and JavaScript: a test double of a read whose accessor returns a Promise was undone, and the run repeated without it, when that accessor's reads were the only ones the run folded.
- Go: a typed flag handle whose constructor cannot be followed is no longer skipped silently. The run now reports the declaration and the reason: `constructor-unresolved` (not declared in your repository), `constructor-unproven` (it may change the key, or is not a boolean flag's constructor), `constructor-last-call`, or `not-a-read` for another mention of the handle in its own file.
- Go: a typed flag handle whose call passes something that calls a function (`NewBoolFlag("key", Default())`) is kept and reported as `handle-argument-call`, since deleting it would stop that call running. A conversion such as `bool(x)` is allowed, and so is a function you list in `side-effect-free-calls`.
- Go: a typed flag handle is no longer trusted when its constructor could put the key in a field the reads may not use (a second `string` parameter, a named string type, a `[]byte`, an embedded struct, a string literal, a field computed from package state or left unset), or builds a type other than a struct declared in your repository. Such a handle is kept and reported as `constructor-unproven`. If you merged a removal from 2.9.0 for a handle whose constructor takes more than one `string` (or a value of a named string type), check that the key the reads used was the one removed.
- TypeScript/JavaScript: a test fake no longer makes every un-awaited read of an accessor refuse the flag as "may be a Promise". A fake in a `tests/`, `test/`, `__mocks__/`, `fixtures/` or `__fixtures__/` directory that provably makes no Promise of its own (such as `(key) => key === flag && enabled`, where `flag` and `enabled` are parameters or literal constants of that file) is not counted; one that returns a call, a `new`, `this.…` or a name bound to anything else, or is async or Promise-typed, still is. A declaration that provably returns a primitive (such as `(key) => key === "a" && true`, or one typed `boolean | undefined`) is no longer counted as possibly async, and a function assigned to a name with a declared function type is judged by that type.

## 2.9.0

### Added

- Go: a flag key held in a package-level typed handle, `var HeaderFlag = NewBoolFlag("header-v5-write", false)`, is now followed when the constructor is declared in your repository and stores its key argument unmodified. Reads such as `ff.BoolFlag(ctx, featureflags.HeaderFlag)` through an accessor you named fold across packages, and the handle is deleted once every read has folded. A handle that is reassigned, has its address taken, has a method called on it, is listed in a registry or is read anywhere the Action does not fold keeps its declaration.
- Go: the new `test-setters` input names the functions your tests set a flag with, such as `Set` for `featureflag.Set(orgID, Flag, true)`. A proven setter that pins the value that stays is deleted, and a test that pins the value that goes is deleted, as for a mocked read. A call that cannot be proven a setter (a method, a non-literal value, an argument that calls something) is left in place and keeps the flag's constant.
- A Go flag read that returns `(bool, error)` is now folded together with its error check. `on, err := client.IsFlagEnabled(ctx, "key", org)` followed at once by `if err != nil { … }` becomes the plain read, the check is removed with the branch the flag made dead, and the rest of the usual cleanup follows (`on` is inlined, stranded locals and imports go). It applies only when `err` is used nowhere else in the function and the read's arguments are names, selectors or literals; `on, _ := …` is folded too. Every other two-value shape is still refused, as before.
- A Python accessor with a key position now resolves a key held in a module constant: `flag_is_active(request, OLD_CHECKOUT)` with `accessors: flag_is_active[1]`, in the same file or through an import (`from consts import OLD_CHECKOUT`, `consts.OLD_CHECKOUT`). The read is folded and the constant's declaration is removed once every reference to it is such a read; a constant also used in another slot or elsewhere is kept, with every read of it, and so is one in a call that has a `*args`, a `**kwargs` or a comment. A run also refuses the flag when a key constant it deleted is still named anywhere afterwards. Before, such a constant gave an empty diff.

- The check that refuses a flag when a deleted Python key constant is still reachable now fails closed: a file that uses the name and has an import that cannot be resolved, a star import of the declaring module, an `__all__` entry, `getattr(module, "NAME")` or a dynamic import naming it all refuse the flag. A call inside a decorator gate (`@flag_is_active(request, OLD)`) is left alone in the key-position constant forms too.
- When a removal deletes a statement that throws or returns a message (a gate's "this feature is not enabled" refusal), the pull request now lists the files that still spell that message, in any language and outside the swept directories too. A client that maps the response, a test that feeds it in and a description that promises it name no flag key, so nothing found them before. Only the message text is searched, never the shared error code on its own, and nothing is edited.
- A TypeScript or JavaScript key constant re-exported under another name, `export { OLD as NEW } from "./keys"`, is now followed: reads through `NEW` are folded and, when the constant goes, only the `OLD as NEW` specifier is removed from the barrel. The importers of `NEW` are found by a second scan, so they are folded too, and a use of `NEW` that is not a flag read keeps the constant.
- An `export * from "some-package"` line in a barrel no longer refuses the whole chain when the package cannot be a file of the checkout: it is declared by a version in a `package.json` above the barrel (or installed as a real directory), is not a workspace package or a `file:`/`link:` dependency, is not redirected by `overrides`, `resolutions` or `pnpm.overrides`, and no `tsconfig` `paths`, `baseUrl`, bundler alias, Babel config or `jest.moduleNameMapper` reaches it. Anything else, a workspace package included, still keeps the constant.
- A TypeScript or JavaScript accessor can now name the position of its key, as a Python one could: `accessors: get[1]` folds `get(state.featureToggles, "old-checkout", false)`, lodash's argument order, and the same works for any accessor that takes the key second or later (`call[1]` for redux-saga's `call(checkForFeatureFlag, "old-checkout")`). Only a string literal in that slot matches; the key in another slot, another key in that slot, an optional call and a call with a spread or a comment among its arguments are left alone. An accessor with a key position is never read as taking its key first, so `get(KEY, state)` no longer folds a constant `KEY` (Python too). A key held in a constant is not resolved in that slot, so the constant stays and is listed. A run whose `languages` includes none of Python, TypeScript and JavaScript now rejects such an accessor at start-up.
- A TypeScript or JavaScript accessor with a key position now resolves a key held in a constant: `get(state, OLD_CHECKOUT)` with `accessors: get[1]`, and redux-saga's `yield call(checkForFeatureFlag, OLD_CHECKOUT)` with `call[1]`, in the same file or through an import. The read is folded and the constant's declaration is removed once every reference to it is such a read; a constant also used in another slot or elsewhere is kept, with every read of it. Subscript reads such as `state.featureToggles[OLD_CHECKOUT]` are still not supported and are listed as references. A run also refuses the flag when a key constant it deleted is still named anywhere afterwards, in its own file or in a file importing it.
- A TypeScript or JavaScript flag-key constant that readers import through a barrel is now folded and removed. `export { NAME } from "./m"` and `export * from "./m"` are followed, through any number of hops and `tsconfig` `paths` aliases, to the module that declares the constant. When the constant is deleted, the barrel's re-export line goes with it, and a file left with no import or export becomes `export {};` so it stays a module. A chain the run cannot read to the end stays `import-unresolved` as before: an `export *` target outside the checkout or that does not resolve, two `export *` that both supply the name, a renamed re-export, a barrel in CommonJS or that does not parse.

### Changed

- A generated file that names a removed flag only in comments (an API type file, a client snapshot) is no longer listed as a comment to reword by hand. A hand edit is overwritten by the next regeneration, and a repository's drift check fails on one. The pull request now names the file once as generated and says to reword the comments in its source and regenerate it. A file counts as generated when its first lines say so (`this file was auto-generated`, `@generated`, `Code generated ... DO NOT EDIT`) or `.gitattributes` marks it `linguist-generated`.
- Go: a function the removal leaves with an empty body is deleted together with its calls, when it is unexported, has no result, and every use in its package is a plain call statement with name, member or literal arguments. The pull request lists each deletion.
- When a Java Mockito stub the run cannot decide refuses the flag, the message now says which of three shapes it is: a setup method (`@BeforeEach` and the like) stubbing the value the flag no longer has, one test stubbing both values, or a stub answering with something other than a plain `true` or `false` literal. Before this change all three read "a test double now stubs a literal where the flag read was", which described only some of them.
- In TypeScript and JavaScript, an argument the removal left equal to the callee's default is now also left out when a test mocks the callee's module, as long as no test can see it: the stand-in (`vi.fn()`, `jest.fn()` or an inline function) declares too few parameters to read it, and the tests only set what the stand-in returns (`vi.mocked(fn).mockReturnValue(…)`) rather than asserting on its calls. The same goes for an option the removal leaves no call setting. A mock in a setup file, a factory the run cannot read, an assertion on the mock's calls, or a stand-in that reads the argument still keeps the argument.
- A Python function whose every `return` the removal made the same `True` or `False` is now reduced to that one `return`, when each statement it drops is provably inert (assignments from literals, `os.getenv`, `str` methods and comparisons between builtin values). Anything else in the function, such as a call to your own code, keeps it as it was.
- A kept C# test named for the removed gate's state is now renamed even when its old name is also written in a Markdown or reStructuredText document. Only a spelling that something can run or parse by name (code, a workflow filter, a test list) still stops the rename. The pull request lists the documents that still spell the old name under the rename, so the prose can be updated.
- An import of a key constant through a gitignored, absent file (a generated barrel such as `index.generated.ts`) is now listed with the reason `generated-barrel`, and the pull request says to generate it before running, instead of a bare `import-unresolved`. A run also refuses the flag when a deleted key constant is still spelled in a file that loads it through any chain of re-exports, a namespace import, a `require`, a dynamic `import()` or a component file.
- In TypeScript and JavaScript, an `if`, `while` or `do … while` condition that was broken inside its parentheses because it was too wide (`if (\n  enabled &&\n  ready\n) {`) goes back on the statement's line when the removal lets it fit the repository's line width, as a wrapped `const` initializer already did. The width comes from your Prettier `printWidth` or EditorConfig `max_line_length`, as for the other joins. A condition you wrapped by hand although it fit, and the parentheses of a `return (…)`, are left as they are.
- A JSX gate component that carries a React `key` is now unwrapped instead of refused. The key moves onto the gate's only child element, or onto a `<Fragment key=…>` around several children (importing `Fragment` from `react` when the file does not already have it). A gate whose key cannot be handed on safely is still refused, with the reason named.

### Fixed

- A C# file holding a verbatim interpolated string with an escaped quote right after a hole, such as `$@"truncate table ""{name}"""`, is now read correctly. Before this fix the rest of the file failed to parse: a file that read the flag stopped the whole flag with an engine error, and a file that only mentioned the key was listed as unprocessed.
- C# code after a `/*` on a `#region`, `#endregion`, `#pragma`, `#error` or `#warning` line is now seen. The compiler treats that text as part of the directive, not as a comment, but the run read it as a comment that hid every line up to the next `*/`, so a flag read there was left in place while the pull request looked complete.
- A C# file is now refused (engine error) when, inside an `#if` block, a `/* */` comment (one inside an interpolation hole included), a verbatim string, a raw string or an interpolated verbatim or raw string holds an `#else`, `#elif` or `#endif` line it did not open, or an `#if` line it does not close. In a branch the compiler skips, that line ends the branch and the code after it builds, but the run read it all as one comment or string, so a flag read in that code was missed and the run reported that nothing matched. Outside every `#if` block nothing is skipped, so such a comment or string (common in source generators) is read as it is and the file is processed as before.
- C# directive text now ends at the end of its line. A `#region` name ending in `\`, a `#warning` or `#error` with no text, or a line break other than a newline (U+0085, U+2028, U+2029) no longer makes the next line part of the directive, and a `//` comment ends at those line breaks too. A flag read on that next line is now rewritten.
- A flag read in a .NET view is now reported. A Razor view (`.cshtml`, `.razor`, `.vbhtml`) or a Web Forms page, control or master page (`.aspx`, `.ascx`, `.master`) that names the key, such as `@if (await FeatureManager.IsEnabledAsync("key"))` or a `<feature name="key">` tag helper, is listed under "still reference this flag" in the pull request body and in the run's output. Views are not rewritten, so such a read is removed by hand. Before this fix the pull request for the C# reads said nothing about the view, and a flag read only in a view gave a run with no changes and no warning.
- A C# Moq or NSubstitute stub that gives a task-returning flag read its value wrapped in a task, as in `.Returns(Task.FromResult(true))`, `Task.FromResult<bool>(…)`, `ValueTask.FromResult(…)` or `new ValueTask<bool>(…)`, is now resolved like `.ReturnsAsync(true)`. A stub of the kept value is deleted, and a test that stubs the removed value is deleted with it. Before this fix the stub was left in place and only listed in the pull request body.
- A Java Mockito stub that wraps a key constant declared in another file in an equality matcher, as in `when(flags.check(eq(FeatureList.NEW_FLOW))).thenReturn(false)` (also `ArgumentMatchers.eq(...)`, `given(...).willReturn(...)`, `doReturn(...).when(...)`), is now resolved like the same stub with the constant alone. A stub of the kept value is deleted, a test that stubs the removed value is deleted, and the constant's declaration is removed. Before this fix the stub was left in place, the declaration was kept, and the reference was only listed in the pull request body.
- A Java class that uses only Lombok's logger annotations (`@Slf4j`, `@Log4j2`, `@Log`, `@CommonsLog`, `@Flogger` and the like) no longer keeps an unread private field or constructor parameter just because the file imports Lombok. Those annotations generate only a `log` field. A file that uses an annotation which generates accessors, constructors, `toString`, `equals`, builders or similar (`@Data`, `@Getter`, `@RequiredArgsConstructor`, ...) still keeps its unread members.
- A file whose only mention of the flag is a gate component keeps its CRLF (or lone CR) line endings when the gate is unwrapped; they were rewritten to LF.
- A gate component that carries a `key` prop is no longer unwrapped (the key told React which list item it was); the run reports it as a refusal. If a removal from an earlier version already merged, check it for this shape.
- When one gate in a file cannot be unwrapped, the other gates on the flag in that file are still unwrapped.
- A Java or Kotlin stub whose key sits inside `eq(...)` is now resolved as a stub of the flag only when `eq` is provably the Mockito or MockK matcher. A bare `eq` counts when the file imports it by name (`import org.mockito.kotlin.eq`, `import static org.mockito.ArgumentMatchers.eq;`) and no Java or Kotlin file in the repository declares a function, method, field, property or parameter named `eq`; inside MockK's `every { }` and `verify { }` blocks, a file that imports `io.mockk` also counts. A qualified `eq` counts when written fully qualified, or when `Mockito`, `ArgumentMatchers` or `Matchers` is imported from `org.mockito` and no repository type has that name. A star import of the library (`import static org.mockito.Mockito.*;`, `import org.mockito.kotlin.*`) also counts, provided every other star import in the file that can bring in functions comes from a package known not to declare an `eq` (JUnit, Hamcrest, AssertJ, Mockito, MockK, the JDK and the Kotlin standard library); beside any other such star import the stub is refused, because that package could supply a different `eq`. Before this change such a stub's test was deleted although it never matched the flag, for instance when a test declared its own `eq`. If a removal from an earlier version already merged, check it for this shape.
- A Java or Kotlin Mockito stub written with the class name on its own line (`Mockito` then `.when(...)`, `BDDMockito` then `.given(...)`, `Mockito` then `.verify(...)`), or with a space before the parenthesis (`when (...)`), is now resolved like the one-line form, for both direct reads and keyless wrappers. Before, it was left in place and listed as still stubbing the read.
- An unread private field of a Java class annotated `@Entity`, `@Embeddable`, `@MappedSuperclass`, `@Document` or `@Table`, or of a Java class that implements `Serializable`, is no longer removed when nothing assigns it or when its constructor parameter is still read. Generated code, such as a persistence mapping, reads every field of such a class, so removing one drops a column. The same applies to a Kotlin property of a class carrying one of those annotations or `@Serializable`. The field is listed in the pull request instead. If a removal from an earlier version already merged, check it for this shape.

- Which Java and Kotlin classes may have an unread private field reported or removed is now decided by what is proven rather than by a list of persistence and serialization annotations. A class is considered only when every class annotation is one known not to read fields (Spring's bean stereotypes, `@Deprecated`, `@Suppress*`, `@Generated`, Lombok's logger and constructor annotations), no field carries an annotation other than an injection or nullability one, and every supertype is either a plain JDK interface or a class of the repository that meets the same conditions. Spring Data and MyBatis-Plus mappings, JAXB, Gson, Realm and similar, a `Serializable` base class from another file, and Kotlin `data` and `value` classes are therefore left alone, whether or not the tool knows the framework.
- A Kotlin or Java call on a value whose declared type is spelled like the wrapper's class is no longer folded when something in scope gives that name another meaning. A type parameter of the enclosing class or function (`class U<Cfg : Base>(c: Cfg)`) and a `typealias` of the class's simple name both beat the import, so the call may be on another type. Such a call is now left alone, and a class wrapper whose simple name a `typealias` also uses is not inlined at all. If a removal from an earlier version already merged, check it for this shape.
- A Kotlin property of the wrapper's name (`val enableX: () -> Boolean`, or an `isX` property that Java reads as `isX()`) now counts as a second declaration of it, so the wrapper is kept instead of inlined.
- A Java `getX()` or `isX()` wrapper is no longer inlined when a Kotlin property of the same name (`val x`, which Java reads as `getX()`) exists in a file that never spells the getter. The wrapper is reported as not unique. If a removal from an earlier version already merged, check it for this shape.
- A Kotlin property declared with a scalar-looking type that is really a function type is now counted as a second declaration of a wrapper's name: a `typealias Boolean = () -> kotlin.Boolean`, an `import ... as Boolean`, or a repository type of that name. An extension property's receiver type is no longer mistaken for the property's type.
- Removing the only primary-constructor parameter of a Kotlin class now also drops the empty parentheses, leaving `class Svc {` instead of `class Svc() {`. A constructor that still carries an annotation or modifier keeps them.
- **Kotlin:** a stub of the flag read in a Kotest `StringSpec`, `WordSpec` or `FreeSpec` test (`"title" { … }`) no longer refuses the whole flag. A stub of the kept value is deleted, and a test that stubs the removed value is deleted. A container left empty goes with its tests: a `context("…") { }`, or a Kotest `"…" should { }`, `"…" When { }` or `"…" - { }`.
- A Kotlin or Java keyless wrapper whose class has the same simple name as a class in another package (an app module's `AppConfigManager` extending the `common` module's `AppConfigManager`) is no longer refused as `name-not-unique`. The two are told apart by package, and the wrapper is inlined, its callers folded and its method deleted, as it is when the superclass has a different name. A class that extends either one, or a same-named class that declares the method too, still keeps the wrapper.
- A Kotlin local that only the removed flag read used, such as the `context` built for `unleash.isEnabled(key, context, false)`, is now listed in the pull request under "no longer read" when its initializer may do work and so cannot be deleted. Before this it was left in place without a word.
- A Kotest `StringSpec`, `WordSpec` or `FreeSpec` declared as an object literal (`val spec = object : StringSpec({ … }) {}`) is recognised as a spec, so a stub of the removed value inside it deletes its test, as it does in a spec class.
- A Kotlin or Kotest test title that names the kept branch is no longer renamed into a title another test in the file already has, which Kotest rejects as a duplicate test name. The title is left as it was. If a removal from an earlier version already merged, check it for this shape.
- A Kotlin stub that wraps a key constant declared in another file in an equality matcher, as in `whenever(flags.check(eq(FeatureList.NEW_FLOW))).thenReturn(false)` or `every { flags.check(eq(Keys.NEW_FLOW)) } returns false`, is now resolved like the same stub with the constant alone. Before this fix the stub was left in place and the constant's declaration was kept.
- A Python accessor with a key position (`flag_is_active[1]`) no longer folds a call that has a `*args`, a `**kwargs` or a comment among its arguments. `flag_is_active(request, *rest, "old-checkout")` could be folded although the key's real position depends on what `*rest` holds. If a removal from an earlier version already merged, check it for this shape.
- A comment directly above the flag's own read, or the variable holding it, is now deleted with that line in Python and Ruby too. It was already deleted in the other languages; in these two the comment stayed behind with nothing to explain. A comment above any other deleted statement is still kept and listed.
- A TypeScript or JavaScript accessor you name in `accessors` that returns a Promise no longer has an un-awaited read folded to a bare `true` or `false`, which changed the function's return type and broke every caller that awaited it. Each un-awaited read is now decided on its own. `Promise.resolve(true)` is written only when the enclosing function is annotated `Promise<…>` or the receiver's declared type gives the accessor an explicit Promise return type. A bare literal is never written when there is any Promise evidence: a `.then` or other member access on the result, an `as Promise<…>` cast, a `Promise.all` argument, `expect(…).resolves`, or a declaration of the name that is or could be async. When a read cannot be folded safely the whole flag is refused, naming the file and the reason, rather than removed in part. Awaited reads fold as before. If a removal from an earlier version already merged, check it for this shape.
- In TypeScript and JavaScript, a destructuring such as `const { orgId, projectId } = useParams()` whose names all lose their last use is no longer left standing, which `noUnusedLocals` and ESLint's `no-unused-vars` reject. It becomes the call alone, like a one-name pattern, so a read-only hook or a call listed in `side-effect-free-calls` is then deleted with its import. In a removal that empties a route guard this way, the guard component is now removed too.
- A TypeScript or JavaScript flag read whose result is destructured is now refused instead of folded. A hook such as `const { value, isReady } = useBooleanFlag('key')` used to become `const { value, isReady } = true;`, which parses but fails `tsc` and leaves `isReady` undefined at run time, so a component waiting on it rendered nothing. The same refusal now covers a read whose result is called, constructed, spread, iterated or tested with `in`, and says why in the run's output. If a removal from an earlier version already merged, check it for this shape.
- A TypeScript or JavaScript argument or prop that equals the callee's default is no longer dropped when a test can see it through a mock the run did not recognise. Now kept: `jest.enableAutomock()`; a JavaScript or TypeScript test config (`jest*`, `vitest*`, a jest preset, or a `vite.config.*` in a repository that uses vitest) that spells `namemapper`, `alias`, `automock`, `projects`, `setupfiles`, `preset`, `resolver`, `moduledirectories` or `modulepaths`, or cannot be read; a JSON jest config (or the `jest` key or a `--config` script of a `package.json`) with `automock`, a `preset`, `setupFiles`, `resolver`, `moduleDirectories` or `modulePaths`, or a `moduleNameMapper` entry that is not `identity-obj-proxy` or a style or asset pattern; `mock.module(...)` and `mock.method(...)` from `node:test` and `bun:test`; a `vi.mock`, `jest.mock` or `jest.doMock` whose module path is computed (`path.resolve(__dirname, './hooks')`); a `spyOn` or `mock.method` whose member name is not a literal; and `vi.spyOn(m, `name`)` or `vi.mock(`./hooks`)` written with a template literal. The same shapes now stop the check that decides whether a `@featureflip/react` test provider can be audited, and the check for an unused option of a mocked function. If a removal from an earlier version already merged, check it for this shape.
- A TypeScript or JavaScript hook that returns an object is no longer treated as a boolean read. When the repository declares the accessor with an object or array return type, or a body returning one, every read of it is refused with the declaration named. A read returned from a `renderHook` callback in a test that then reads `result.current.value` is refused too. Before, `renderHook(() => useBooleanFlag('key'))` became `renderHook(() => false)` and the test failed when it ran. If a removal from an earlier version already merged, check it for this shape.
- A TypeScript or JavaScript file that imports a flag's key constant from a module named after the key (`import { OLD_CHECKOUT } from "./old-checkout"`) is now rewritten whatever its file type. A `.tsx` or `.jsx` reader used to be reported as another language and left alone, with the declaration kept, because the key inside the import path counted as the file naming the flag. A module path is no longer read as a mention of the key.
- A test stub or verification of a removed read whose key is a wildcard
  matcher (`every { unleash.isEnabled(any()) } returns false`,
  `when(unleash.isEnabled(anyString()))`, `It.IsAny<string>()`) is now listed
  in the pull request under a warning. It names no key, so nothing reported it
  before, and a test that relied on it to reach the deleted branch went red
  with no mention in the pull request.
- A C# Moq `Setup` or `Verify` of a flag read written in the fluent layout, with the mock on its own line and `.Setup(...)` and `.ReturnsAsync(...)` on the lines after it, is now resolved like the same stub on one line. A Go gomock chain wrapped after the mock (`m.` then `EXPECT().` on the next line) is resolved the same way. Before this fix the line layout alone decided it: the wrapped stub was left in place and only listed in the pull request body.

## 2.8.1

### Fixed

- The GitLab CI/CD template (`gitlab/templates/flag-cleanup.yml`) and the Bitbucket Pipelines example (`bitbucket/bitbucket-pipelines.yml`) are now published in this repository. In 2.8.0 they were missing, so the README's `include: remote:` URL returned 404 and a GitLab pipeline using it could not start.

## 2.8.0

### Added

- Bitbucket Cloud support. On a repository hosted on Bitbucket Cloud, the image runs as a Bitbucket Pipelines step and opens one pull request per stale flag, with the same guarantees as on GitHub: a pull request you declined is never opened again, and `archive-sweep` (with or without `deployed-refs`) archives a flag only once its removal merged into the base branch from the repository itself. A stale flag's removal opens as a draft; where Bitbucket does not hold it as one, the description carries a "Not ready to merge" notice instead. Bitbucket pull requests have no labels, so `pr-labels` is logged and ignored there. An example pipeline ships as `bitbucket/bitbucket-pipelines.yml`, and the run needs a `BITBUCKET_ACCESS_TOKEN` repository access token with the `pullrequest:write` and `repository:write` scopes.
- A C# `//` or `///` comment that names the removed gate (by its key, or by a type the run deleted) now loses the clause that only the gate made true, instead of being left for you to reword: `, once <gate> is on`, `only once that gate is on`, the purpose clause `so that turning the flag on takes effect without a redeploy, and so <rest>` (leaving `so that <rest>`), `once <gate> is on and the <noun> has run` (leaving `once the <noun> has run`) and `, gated on <gate>, so flipping that flag takes effect without a redeploy`. Only for a flag that served `true`, only these shapes, and only in comment text: XML documentation stays well-formed, the paragraph is filled again no wider than it was, and a comment that names another gate, holds a tool directive or uses another state word is left and listed as before.
- The CircleCI orb takes a `forge` parameter (`github`, `gitlab` or `bitbucket`), with `forge-token` naming the variable that holds the GitLab or Bitbucket token, and `forge-server-url`/`forge-api-url` for a self-managed GitLab. On GitLab or Bitbucket the repository's path, including a GitLab subgroup, is read from the project's clone URL. Left at `github`, the orb runs exactly as before.
- Any CI provider can run the image by naming the forge with `FLAG_CLEANUP_FORGE`, `FLAG_CLEANUP_REPOSITORY` and `FLAG_CLEANUP_FORGE_TOKEN`, plus `FLAG_CLEANUP_API_URL` and `FLAG_CLEANUP_SERVER_URL` for GitHub Enterprise Server or a self-managed GitLab. The README's "On any other CI" section has a `docker run` example.
- GitLab support. On a project hosted on gitlab.com or a self-managed GitLab instance, the image opens one merge request per stale flag, with the same guarantees as on GitHub: a stale flag's removal opens as a draft, a merge request you closed is never opened again, and `archive-sweep` (with or without `deployed-refs`) archives a flag only once its removal merged into the base branch from the project itself. It ships as a CI/CD template, `gitlab/templates/flag-cleanup.yml`, and needs a `GITLAB_TOKEN` project access token with the `api` scope (`read_api` is enough for a pipeline that only runs `archive-sweep`). `archive-on-merge`, `archive-on-deploy` and `pr-command` stay GitHub-only and exit `2` elsewhere with a message saying so.
- `FLAG_CLEANUP_FORGE_TOKEN`, when set, is the forge token in every mode, in place of `GITHUB_TOKEN` or `GITLAB_TOKEN`.

### Changed

- A comment that joins the removed flag to something else with `+`, `&`, `&&`, `and` or `AND` now loses the flag half when the flag served `true`: `// release flag + Pro plan` becomes `// Pro plan`, and a doc line "the `k` release flag AND a Pro plan." becomes "a Pro plan.". This applies to a comment that names the key, and to the comment at a call of a function the removal took the flag's only read out of. A comment with an `or`, a third part, a negation, a condition or another key is still left and listed.
- A `key=value` item naming the removed flag in a comma-separated list inside a comment (`FORCE_FLAGS=k=true,a=1`) is removed with one comma, unless that would empty the list.
- C#: a test whose middle the run cut out, left named for what happened at the removed value (`Job_DoesNothing_UntilTheGateIsOn`), is now folded into its sibling when what is left arranges and acts, token for token, as exactly one other bare `[Fact]` of its class does and both then only assert. Its assertions the sibling does not already make are added at the end of the sibling, and the test is deleted. The pull request lists each fold instead of asking you to rename the test or compare it with the sibling.
- C#: a file that names the flag's key only as plain string arguments of calls that read no flag (a Quartz job identity, a scope or log name, an `Assert.Contains`) is no longer listed under "still reference this flag". The pull request lists each such line, with its text, in a note of its own.
- The C# "comments next to changed code describe a flag's state" report no longer fires on ordinary words that a deleted comment happened to contain, or on a bare "the flag" role mention.
- The report of test titles that still describe the removed branch is stricter. A kept title is listed only when it speaks of a flag's state or readiness ("when the flag is off", "waits for flags to load") and shares a word with a test deleted from the same `describe` group. In a repository about feature flags, titles that merely mention "flags", "toggle" or another flag's name are no longer listed.
- A kept test whose own body pinned the removed flag to the kept value now has a trailing "even with the gate on" (or "when the flag is on") dropped from its title, and is reported as a renamed test. A test that pinned no flag, or another flag as well, keeps its title.

### Fixed

- A Featureflip test provider that the removal left empty is now unwrapped when the test file imports it through an `export { name } from './module'` barrel, as a repository's `index` file usually exports it.
- C#: a reflection lookup that loops over a `private` field holding only constant names (`private static readonly string[] Names = ["_a", "_b"]; foreach (var n in Names) type.GetField(n, …)`) no longer makes every string in the repository that spells a removed gate's member count as a possible mention. Such a lookup in a test helper used to leave the whole gate family partial. The same goes for a local `string[]` written as a collection expression.
- C#: a lookup name looped over an array of another element type (`new Name[] { "A" }`), or through a loop variable of another type (`foreach (Name n in …)`), now counts as computed: a conversion of your own may turn each string into any name.
- C#: a lookup name looped over a local array whose `Count` is read, or through `var` in a repository that declares a type named `var`, now counts as computed; so does a name written with a Unicode escape or a soft hyphen that decodes to the array's name.
- C#: a private field's constant names now hold only while no reflection lookup anywhere in the repository, in any project, could reach that field by a computed name, a pattern, an ignore-case match, an alias or an escaped type name.
- C#: a by-name lookup whose binding flags are held outside the call (a constant of another class, a local) now has the strings of its file matched in any case, as `IgnoreCase` written in the file already did.
- C#: binding flags count as plain only when they name real members of the framework's enum that no type, alias or extension block of the repository could shadow; a `/*` on a preprocessor line, or a comment that swallows a preprocessor line, now makes its file count as holding a lookup of any name.
- **TypeScript and JavaScript (JSX):** a gate component that the removal left
  only waiting for the flags and then rendering its `children` is now deleted
  in more of the cases where nothing can still reach it. A comment elsewhere
  that names it no longer keeps it. A comparison opening a sentence
  (`Like BillingGate, it waits…`) is cut, the next word capitalised
  (`It waits…`), and listed as edited, when that word is plain lowercase and
  no same-named component stays in the directory the run sweeps; any other mention is
  left as written and listed for you to reword. A triple-slash directive
  (`/// <reference path="…" />`) naming the component or its file still keeps
  it, since the compiler reads it. A same-named
  component of another package, with its own users and tests, no longer keeps
  it either, and nor does a mention in prose or in source of another language
  (`.md`, `.py`, …). A mention in markup that can load a component (`.mdx`,
  `.html`) still keeps it.
- Before deleting such a component's file, every module the file imported,
  named or bare, must still load wherever the component was used: it is
  React or React Router, declared in `side-effect-free-modules`, proven to do
  nothing when it loads, or imported anyway by every file that rendered the
  component. Otherwise the file stays, and the pull request names the module.
  This replaces the rule that kept the file only for a bare import.
- A test file other than the component's own that renders it now keeps the
  wait, named in the pull request, rather than having its elements unwrapped.
  The component's own test file is deleted with it only when it tests nothing
  else: every module it imports is the component, a test library, React or
  React Router, a Featureflip SDK, or a module declared in
  `side-effect-free-modules` whose only names it uses are the SDK's
  `TestFeatureflipProvider` or your wrapper of it, as an element. A test that
  loads another module some other way (`import()`, `vi.importActual`,
  `jest.requireActual`, `importOriginal` given a module) keeps the component.
- **Every language:** the pull request no longer lists what other steps did
  inside a file it deletes outright (a flag-keyed entry removed, a test
  deleted or renamed, an argument left out): the note announcing the
  deletion covers that file. Rows about files that stay are unchanged.
- A discarded hook call kept because a test mocks the hook, and then deleted
  because `side-effect-free-calls` names it, is now reported once, as
  deleted, and its package's import goes with it as when the hook's own audit
  deletes it. A note that code was kept is dropped when a later step of the
  same run removed that statement.

## 2.7.0

### Added

- **C#:** a kept test that is renamed because its name held the removed gate's
  state now takes its references in the same file along: a `nameof(Test)`,
  `nameof(Type.Test)` or a `///` `cref="Test"` pointing at it is renamed too,
  where one used to keep the test as it was. Any other spelling of the name
  (another file, a string, a comment that is not a `cref`, a document, a
  `nameof` qualified by a different type) still keeps the rename from
  happening.
- **C#:** a kept test whose name speaks of several gates (`EitherGateOff_…`,
  `BothGatesOn_…`) after the run removed one of them is listed in the pull
  request, since the name no longer says which gate is left.
- **C#:** a test the run cut down, whose statements begin exactly
  as a sibling test in the same class does, up to its first assertions, is listed as one that may
  now duplicate that sibling. Nothing is deleted.

### Changed

- A kept TypeScript or JavaScript test titled `… even with <flag> on` (or `off`, when that is the kept state) now loses that clause, including in an `it.each([…])('…', …)` title. Other `even`, `regardless` and `whether` titles are still left as they were.

### Fixed

- **TypeScript and JavaScript:** a call or parameter list holding one item on
  its own line with a trailing comma, such as `label(\n  true,\n)`, could be
  left as `label(\n  ,\n)` when that item was removed. That does not parse, and
  nothing refused it. The list now collapses to `label()`, and any edit that
  would leave a comma with nothing before it is refused. Check any such
  removal already merged.
- **Kotlin:** two kept tests whose names reduced to the same name were both
  renamed to it, which does not compile (conflicting overloads). A rename is now
  refused when its new name is already declared in the file, backticked or not,
  or was produced earlier in the same run. Check any such removal already
  merged.
- **TypeScript and JavaScript:** a kept test could be renamed even though a
  stored snapshot was keyed by its old title, so the snapshot no longer matched
  and the test run failed. A file that uses a stored snapshot or screenshot
  matcher, or whose snapshots are stored in the repository, is no longer
  renamed, and a rename that could give two tests in a file the same name is
  refused. Check any such removal already merged.
- **C#:** when a kept test could not be renamed because its name is spelled
  elsewhere, the pull request could name the test's own declaration as that other
  spelling. It now names the spellings that actually keep the rename, up to
  three and a count of the rest.
- C#: when a removal deletes a type, such as a gate interface or its test fake, a file that used it no longer keeps a `using` of that type's namespace with nothing left to import. The directive is deleted only when the namespace is your own (under a project's root namespace), the file spells none of the namespace's other types, and nothing in the namespace can add a name the file uses without spelling it (an extension method or block, a `partial` or attributed type a source generator may extend, a type inside `#if`, a Razor component). The pull request lists each one with the other unused bindings, and IDE0005 no longer flags them.
- C#: a type declared inside `#if` is no longer invisible to the checks that look across files. A file holding one is treated like a file that does not parse, so every question about a name it spells fails safe. In particular, a removal no longer deletes the `using` directives of a namespace it would empty while such a type is declared in it; the leftovers are kept and listed instead. Check any such removal already merged.
- **TypeScript:** a test helper whose parameter every call now passes `{}` to loses the parameter. After a removal turns `renderWithFlags({ 'old-checkout': true })` into `renderWithFlags({})`, the helper becomes `renderWithFlags()`, each `flags={flags}` it handed the parameter to becomes `flags={{}}`, and that is left out in turn where the provider's declaration defaults it. A parameter typed `Record<string, never>` goes the same way when it sits in a test file the removal changed. The helper can be declared inside a `describe` block. A parameter read more than once, or inside a function the helper builds such as a `wrapper` handed to `render` (including a curried one), goes only when every receiver is the React SDK's `TestFeatureflipProvider` or a component that defaults the prop to `{}` and only passes it on to one, so no component sees a new object where the helper held one. A file that mocks the SDK package (including with a computed name), a setup or shared mocks file that does, a `__mocks__` replacement for it, a config that aliases the package (including by wildcard, or through Babel), or a vendored or patched copy of it, keeps the helper. The reads go to an element with no type arguments and no generic declaration in the file, and an edit that would leave a stray comma such as `f(\n  ,\n)` is refused. The pull request no longer lists these calls as override literals left empty.

## 2.6.0

### Added

- **Comments:** a comment that names the flag (or a type the run deleted) and
  also says something else is now cut down to what is still true instead of
  being kept for you to reword: ``// Gated on the `k` flag. Retries twice.``
  becomes `// Retries twice.`. Only a sentence that names the flag and says
  nothing else is deleted (the same word test as for a whole comment, applied to
  that sentence), so a fact, a condition, a warning or another name in the
  sentence keeps it, and so does `no`, `not`, `never`, `still`, `true`, `false` or `check`, or two of `enabled`, `disabled`, `on`, `off`. Nothing is cut inside a numbered list or from an item with indented children. The comment is also left alone when the cut would leave a
  `<summary>`, `<param>` or JSDoc tag empty, when the next sentence leans on the
  cut one (`This …`, `It …`, or a common dependent phrasing such as `Only for admins.`, `Off by default.`, `Rolls out to 10% of users.` or `Remove after launch.`; this is a list of common phrasings, not a proof that a sentence stands alone, and a dependent sentence worded some other way, like `Users see the new UI.`, can still stay), when a lead-in or a comma is left hanging, when
  brackets or quotes would stop pairing, when a full stop cannot be told from a
  sentence end, and when any line is a tool directive (`//go:embed`,
  `eslint-disable`, `noqa`, a licence header, …). Line prefixes, indentation,
  line endings and a byte-order mark are kept, and the pull request lists each
  reworded comment, before and after. This covers every language the comment
  removal covers.
- **TypeScript and JavaScript:** when a function called by its bare name read the
  flag in its body and no longer does, a comment at a call of it that contains
  "flag" or "gate" (a trailing `// release flag + Pro plan`, or the comment
  directly above the statement) is listed in the pull request. It is only
  reported, never edited: the call did not change and the comment names no key.
  A call counts in the function's own file or a file that imports it from that
  module (also under an `as` alias), within the directory being processed, and
  not where a parameter or local of the same name stands in for it; methods are
  skipped.

### Fixed

- Archiving a flag now sends a change reason, so `archive-on-merge`, `archive-sweep` and `archive-on-deploy` work in a Featureflip project with a critical environment that requires one. The reason names the merged removal pull request and appears in the project's audit log. If Featureflip still refuses an archive for a missing reason (`422 change_reason_required`), the run reports that directly instead of a generic error.
- **TypeScript:** when a removal takes an option off an exported function and writes its default where the function read it, a literal that now equals the next callee's own default is left out too. `useThing(id, { enabled })` forwarding to a callee declared `{ enabled = true }` becomes `useThing(id)` instead of `useThing(id, { enabled: true })`. Every existing check on a left-out default still applies, including the refusal when a test mocks the callee's module. The pull request now describes such an option as removed because every call in the checkout was read, not as a parameter of a function that nothing outside its file can call.

## 2.5.0

### Added

- **TypeScript and JavaScript:** a discarded call to a read-only framework
  hook that a removal leaves behind (`useParams<{ orgId: string }>();` once
  nothing reads the route parameter) is deleted without being listed in
  `side-effect-free-calls`: React Router's `useParams`, `useLocation` and
  `useMatch`, React's `useContext`, and the Featureflip React SDK's
  `useFeatureflipClient` and `useFeatureflipStatus`.
  Only when the call is that package's own export and runs unconditionally at
  the top of its component; one inside a condition, a loop or after an early
  return is kept, and so is one whose hook a test mocks or spies on (it is
  listed). When it was the file's last use of the import, the import
  goes with it. The pull request lists each call deleted this way.
- **TypeScript and JavaScript tests:** a kept test that still describes the
  removed branch is now listed in the pull request, under "test lines may
  still describe the removed branch": a negative assertion
  (`expect(screen.queryByText('X')).not.toBeInTheDocument()`, `.toBeNull()`)
  on text only the removed branch showed, and a title that speaks of the flag
  without naming it and shares a word with a test the removal deleted from
  the same file. Nothing is edited.
- **TypeScript and JavaScript tests:** a Featureflip test provider whose flag
  overrides the removal emptied (`<TestFeatureflipProvider flags={{}}>`) is
  replaced by what it wrapped, and its import removed, when nothing the test
  renders can read a flag: no module the test file loads, followed through
  every module those load, loads a `@featureflip/` package. The React SDK's
  own provider and a wrapper of it in your repository both count. A provider
  around a tree that reaches a flag read, however deep, is kept, and so is
  one around a module that cannot be resolved or parsed. The pull request
  lists each provider unwrapped.
- **TypeScript and JavaScript (JSX):** a wait for the flags to load that the
  removal left guarding nothing now goes. When a component waited for the
  flag client to be ready (`if (!resolved) return <Spinner />;`) only so that
  its own flag read would not act on the value read before then, and the
  removal took out the last flag read in it, the early return and the hook
  call it tests are deleted. The wait is recognised from the React SDK's
  `useFeatureflipStatus()` (destructured `isReady`) or from a hook of your
  own that reaches it through named imports and re-exports and does nothing
  but read the client's status, call its `initialize`, and keep React state.
  The hook must also return a wait (`isReady`, combined only with its own
  state and `|| isError`): one returning `!isError` is an error fallback and
  is left alone. Nothing else left in the component may be able to read a
  flag: every name left in it, called, rendered or handed on as a value
  (`createElement(Page)`, `<Route Component={Page} />`), must be bound inside
  it, an HTML element, or a React or React Router hook or one of a few of
  their components (`Navigate`, `Outlet`, `Link`, …). The wait is kept, and
  named in the pull request, when a test file drives it (it names the hook,
  as a mock does, and imports the component through your modules) and, when
  the component itself stays (below), while a test file renders the
  component.
- When that leaves a component named for a gate (`…Gate`, `…Guard`) that
  only renders its `children`, every `<Gate>…</Gate>` in the repository is
  replaced by its one child element, the import of it goes, and the
  component's file and its own test file (named for it, holding nothing but
  setup and groups named for the component) are deleted. This needs every use
  of the component proven, as for a prop removed from an exported component:
  an element with attributes or with anything but one child element, a
  re-export, a namespace import, a mention of the component or its file
  anywhere but the import (a `vi.mock` of its path), or a bare import in its
  file (`import './theme.css';`) keeps the component and its files.
- The pull request lists each wait and component removed, and each wait kept
  with the reason.

### Changed

- **C#:** a static helper that the removal leaves doing nothing but calling
  one method on one of its parameters
  (`ForStorage(string secret, IProtector protector) => protector.Protect(secret)`)
  is inlined: every call becomes the call it forwarded
  (`_protector.Protect(secret)`) and the helper goes with its doc comment.
  This happens only for a helper the run itself reduced, when every call in
  the repository is found and passes plain values, nothing can reach the
  helper by reflection, a `cref` or a method group, and the called method
  is the only one of its name on a class or interface the repository
  declares, taking and returning the same types. A helper that cannot be
  inlined is kept and listed in the pull request with the reason, since its
  doc comment may still describe the removed flag.
- **C#:** when a gate interface's removal leaves an xUnit `[Theory]` with a
  single `[InlineData]` row, the theory becomes a `[Fact]`: the row and the
  parameters go, and each parameter's value is written where it was read,
  with whatever that value makes constant folded like a flag read
  (`if (false) { … }` goes). This is done for `bool`, `int` and plain
  `string` parameters, and only when the method carries nothing but
  `[Theory]`, the row and `[Trait]`. A `string` value is written only
  where it cannot become part of a constant expression: as an argument, an
  assigned or initial value, a `return` value or an interpolated value. An
  `int` value is written only as an assigned or initial value, a method's
  `return` value or an interpolated value, where its type is fixed: as an
  argument, an initializer's element or a lambda's result, the constant
  could choose another overload than the variable did (`F(2)` calls
  `F(byte)` where `F(n)` called `F(long)`).
  A theory with `[MemberData]`, `[ClassData]` or any other attribute that can
  add rows, whose parameter is assigned, passed by `ref`/`out`, read under
  `nameof`, declared again inside it or used anywhere else, or with a file
  named for it (a snapshot such as `Tests.Method_on=True.verified.txt`),
  keeps its one row. The pull request lists each theory rewritten.
- **C#:** a test kept by a gate interface's removal whose name holds the
  gate's kept state as a part of its own (`EnsureCanSet_GateOn_Passes`,
  `Process_WithTheExpirationGateOn`) is renamed without that part
  (`EnsureCanSet_Passes`, `Process`), when nothing else in the repository
  spells the method's name (comments and documents included), no file is
  named for it (a snapshot such as `Tests.Method.verified.txt`), neither the
  test's class, another part of it nor a class it derives from already has a
  member with the new name, and the test itself ties the name to the removed
  gate: the name names the gate (`ExpirationGateOn`), the test's body uses
  the removed gate, or the removal deleted a test beside it whose name holds
  the opposite state and shares another part with it (`GateOn_PastExpiry_…`
  and `GateOff_PastExpiry_…`). A name that also names another gate, or a
  test whose body uses another gate, is left alone.
  A name about the removed gate that cannot be renamed, or that names the
  state the removal deletes, is listed in the pull request for a person to
  rename.
- **C#:** when a test is cut down to the part that runs at the kept value, and
  its name says what happened at the removed one
  (`Job_DoesNothing_UntilTheEncryptionGateIsOn`, `GateSwitchedOff_…`), the
  pull request's note about the cut now says the name is false, so a reviewer
  can rename the test or delete it.
- **Every language:** the doc comment of the function, method, class or
  component that holds a folded read (a `/** … */` directly above it, or above
  the `export`/`const` that names it) is now reported when it describes a
  flag's state or says "the flag", even when the fold sits far down the body
  and the comment never names the key. It is listed by the branch it
  describes, from the sentence that describes one. It is never edited.
- **TypeScript and JavaScript:** in a repository with several packages, a computed `import(name)` or `require(name)` in an unrelated package no longer blocks removing an unused prop or option from an exported component or function. Such a load still blocks it when the file holding it could load the component's package: a file in the same package (the same nearest `package.json`), in a package that lists the component's package by name in its `dependencies`, `devDependencies`, `peerDependencies` or `optionalDependencies`, or in no package at all. It also still blocks it when a `package.json` on the way cannot be read, or when the component's own file has no `package.json` above it. A bundler glob (`import.meta.glob`, `require.context`) blocks it wherever it is, since its pattern can name another package's files by a relative path.
- **TypeScript and JavaScript:** when a removal reduces a local to another local's name (`const visible = enabled && canManage;` becoming `const visible = canManage;`), the alias is removed and its reads use the original name, `{ visible }` becoming `{ visible: canManage }`. Both must be `const` declarations of the same block, and neither name may be declared or assigned again there. An alias the removal did not produce is left alone.

### Fixed

- **C#:** a flag `if` whose kept arm holds a `return`, `throw`, `break`,
  `continue` or `goto` inside a `#if` branch is no longer rewritten when code
  follows it. The fold keeps the arm's braces because of the directive, so in
  a build that defines the symbol the code after the `if` became unreachable
  (CS0162, an error under `TreatWarningsAsErrors`). The flag is refused,
  rather than left as a pull request that breaks one build, when something
  follows the arm. A jump that is conditional, that leaves a loop inside the
  arm, or that has nothing after it is still folded.
- A comment directly above the flag's own read, a variable holding it, or its registry entry is now deleted with that line instead of being left behind with nothing to explain. Registry entries are covered in every language; reads and variables in every language except Python and Ruby, where such a comment is still left in place. Before, a comment above a deleted read that did not describe the flag's state was only listed, and a comment above a deleted registry entry was not noticed at all: it stayed in place, and in the middle of a registry it then sat above the next flag's entry as if it described that one. Each removed comment appears in full in the pull request. A comment above a registry entry that the next entry may share (the next entry follows with no comment of its own) is kept and listed rather than deleted, as is a comment above any other statement the run deletes, including one that uses the read inside something else, such as an assertion or an argument.
- **TypeScript:** a parametrised test title, such as `it.each([...])('hides the field when the flag is on', cb)` (also `test.each`, `describe.each`, the `.only.each` and `.skip.each` chains and the tagged-template form), is now treated as a title instead of live data. A title naming the flag no longer keeps its registry entry and every other flag-keyed entry in place, which could leave a test failing because its override no longer did anything. These tests are not deleted or retitled, since one declaration stands for several runs.
- **TypeScript:** an override deleted because its value is a name that is provably a boolean is no longer also listed under "deliberately left in place" when a registry entry was being kept. It was listed in both places, and the diff showed it removed.
- **TypeScript:** a test helper that sets a flag override from a destructured option, `function renderGate({ ssoFlag = false } = {})` feeding `flags={{ 'my-flag': ssoFlag }}`, no longer keeps the option after the override is removed, which left an unused binding for ESLint to reject. The option now goes from the helper and from every call, and when it was the only option, the whole parameter and the argument go with it: `renderGate({ ssoFlag: true })` becomes `renderGate()`. Each call pins the flag to the value it passes, or to the option's default, so a test passing the removed value is chosen by its title like any other pinned test. This needs a `true`/`false` default, a helper declared once in the file and not exported, and calls that pass an object literal with a `true`/`false` value or no value for the option. A spread, a computed key or a non-literal value leaves the helper and its calls as written.
- **TypeScript and JavaScript:** a stranded import of a local module that only loads an audited `@featureflip/*` SDK is now deleted in a project whose root `tsconfig.json` is a solution config (`"files": []` plus `references`, the Vite template's default). Before, such a config made the proof give up, so the import stayed behind as a bare `import './useFlag';`. The configs a solution config names are read the way module resolution already reads them. The import is still kept when the referenced configs disagree, when one cannot be read or sits outside the checkout, or when a referenced config has a `paths` entry or `baseUrl` file that could answer the SDK's name.
- **TypeScript:** when the removal leaves out the last argument that set an option, `useRole(id, { enabled: true })` becoming `useRole(id)`, the option no longer stays on the function with nothing left to set it. It now goes from the declaration, the whole parameter when it was the only option, and each read inside the function gets the default instead: `useMembers(id, { enabled })` becomes `useMembers(id, { enabled: true })`. This works for an exported function, including a hook called from other files, when every other mention of its name in the repository is a call or a plain named import of it. A re-export, a namespace import, an alias, a call that spreads its options or still sets the option, or a read in a condition leaves the option as written.

## 2.4.0

### Added

- **Kotlin:** OpenFeature reads are removed. `client.getBooleanValue("KEY", default)`, with or without an `options` argument (and the OpenFeature Java client's forms when called from Kotlin), folds the way `boolVariation("KEY", default)` does, with the key as a literal or a `const val` in the same file, in a file that imports something from `dev.openfeature`. A test's MockK or Mockito stub of the read is resolved the same way as for `boolVariation`, under the same per-file import rule: in a test file that imports nothing from `dev.openfeature`, a stub is left as it is, and one that names the key directly refuses the flag like any other read. `getBooleanDetails`, the non-boolean accessors and a safe call (`client?.getBooleanValue(…)`) are left alone. A read of the flag through `getBooleanValue` in a file that imports nothing from `dev.openfeature` refuses the flag and names the file, since nothing there proves the receiver is an OpenFeature client. A `getBooleanValue` read of a key constant declared in another file, and a function that only returns the read, are followed as they are for `boolVariation`: the read folds and the constant goes once nothing else mentions it, and the function is inlined at its callers and deleted. A `getBooleanValue` read on a line of its own, whose value is discarded, is deleted as a `boolVariation` one is. The same per-file import rule applies to the file holding the call, so a reader of another file's constant, or a function wrapping the read, in a file that imports nothing from `dev.openfeature` refuses the flag and names that file.

### Fixed

- **Kotlin:** a read whose value is discarded, such as a warm-up call `client.boolVariation("KEY", default)` on a line of its own, is now deleted instead of being left behind as a bare `true` or `false` statement. That happens where the statement's value cannot be used: before another statement, anywhere in a function's `{ … }` body, an `init` block or a loop body, and in an `if` with no `else`. The last statement of a lambda, or of an `if`, `when` or `try` branch, is that construct's value, so a read there still folds to its literal.

## 2.3.0

### Added

- Laravel Blade views (`.blade.php`) are rewritten, as the new `blade` language (on by default). A flag read in an `@if`, `@elseif` or `@unless` condition folds the directive and keeps the surviving arm's markup byte for byte; a rung served true in the middle of a chain becomes its `@else`. A read in a `{{ … }}` or `{!! … !!}` echo folds in place, keeping the echo's delimiters. With `accessors: active`, Laravel Pennant's `@feature('KEY')`, `@elsefeature('KEY')` and `@unlessfeature('KEY')` fold the way `Feature::active('KEY')` does. A deleted directive takes its line, so the view renders as before. Left alone: `@feature` with a value or an array, `@verbatim`, `{{-- --}}` comments, `@{{ }}` and `@@` escapes, `@php` blocks, raw `<?php ?>` and the arguments of other directives; a read there is listed under "still reference this flag". Inside `<pre>` and `<textarea>` a deleted directive's indentation stays, since it was rendered. Only Laravel's own, Pennant's and Livewire 3's directives may sit inside a conditional that is folded: a view with a custom `Blade::if` or `Blade::directive` there, or raw PHP or `@php` opening or closing a block there, is left as it is and listed with the files the engine could not process. A rewrite that would reach a custom directive, or leave a Blade block without its opener or closer, is refused.
- PHP: Laravel Pennant class-based features are removed. A class whose `#[Name('KEY')]` attribute or public `$name` property is the flag's key is read as `Feature::active(Voucher::class)`, `feature(Voucher::class)` or `Feature::for($user)->active(Voucher::class)`; those reads now fold like `Feature::active('KEY')`, the imports they leave unused are removed, and the class's file is deleted once nothing else in the repository names the class. A class something else still names (a test's `Feature::define`, a Blade view, `new`, `extends`, a string) is kept, its proven reads still fold, and the pull request lists the line that kept it. A class that holds the key but cannot be proven to be named by it is listed as `feature-unproven`.

### Changed

- **All languages:** runs are faster. Each rewrite rule is now prepared once
  per run instead of once per flag, so a run that removes several flags no
  longer repeats that work for each one. Swift gains the most, since two of
  its rules took seconds each to prepare.
- The `php` language no longer takes `.blade.php` files; they are the `blade` language's. A run configured with `languages: php` alone lists a Blade view that reads the flag under "still reference this flag", as before.
- **All languages:** before a call to a removed wrapper, or to a member the
  cleanup reduced to a constant, is folded, the Action now checks that the
  call it proved is still at the position it recorded. If it is not, the flag
  (or, for a constant member, the member) is left as written and the run
  reports why, instead of editing whatever code had moved into that position.

### Fixed

- **C#:** a flag read in or under an `if` or loop that a preprocessor
  directive splits (an `#if … #endif`, `#region` or `#pragma` between its arms
  or standing as one of them, outside an arm's braces) is now refused instead
  of rewritten. These shapes used to be rewritten in a way that changed what
  some build runs, or did not compile:
  - an `if` alone in a `#if` block after an `else` (`else` / `#if X` /
    `if (<read>) { … }` / `#endif`): only its first statement stayed under
    the `else`, or the statement after the `#endif` became the `else`'s body;
  - an `if` inside a `#if` block followed by an `else` after the `#endif`,
    which belongs to that `if` in builds defining the symbol;
  - an `else if (<read>)` inside a `#if` block followed by an `else` after
    the `#endif`, which was left with no `if` in builds defining the symbol;
  - an `if` right after an `if` or loop whose arm is a `#if` block with no
    `#else`: in builds without the symbol that `if` is the arm, and only its
    first statement stayed under it;
  - an `if` whose body is a `#if` block with no `#else`: the statement after
    the `#endif`, which is the body in builds without the symbol, was kept
    running;
  - an `else if (<read>)` whose body is a `#if` block, written as
    `else #if`, which does not compile;
  - a `#region`, `#pragma` or `#nullable` line between an `if`'s arms, which
    was deleted with the `if`.
  - a `#region` pair in the code after a folded `return`: the `#region` line
    was deleted on its own, leaving an `#endregion` that does not compile.

  If an earlier release opened a pull request removing a flag read in one of
  these shapes, check its diff against every build configuration you ship.
- **Go:** removing the longest key constant from a `const ( … )` block, or the
  longest key from a flag-keyed map literal, no longer leaves the lines around
  it padded for a name that is gone. They are re-padded the way `gofmt` pads
  them, so `gofmt -l` stays clean and there is no `gofmt -w` step to run before
  merging. A block that was not `gofmt`-formatted to begin with is left as it
  was.
- **Python:** a decorator gate named with the position of its key
  (`accessors: flag_required[1]`) is now handled like the first-argument form.
  `@flag_required(SWITCHES, "old-checkout")` is deleted when the flag is
  removed serving `true`, and the flag is refused, naming the decorator, when
  it is removed serving `false`. Before, the decorator was left in place in
  both directions. A name, attribute or plain literal before the key is
  allowed; anything else there refuses the flag in both directions.
- **C#, Dart, Python and Swift:** a wrapper named after its own flag, such as
  `boops()` reading `boolVariation("boops", …)`, was kept by that read's key,
  and by the key of any other read of the flag. The string is the flag's key,
  not a lookup by name, so the wrapper is now removed and its callers inlined,
  as in PHP, Kotlin and Ruby. A string that names the wrapper anywhere else
  still keeps it.
- **Swift:** `if ready(), <read>` (a call ahead of the flag read in a
  condition list) served false no longer deletes the statement, which dropped
  the `ready()` call that Swift runs before it reaches the `false`. The file
  is refused instead, and the same goes for `guard` and `while`. The refusal
  now says that an earlier clause of the condition list runs code, rather than
  that the literal is "still bound to a name or still tested". If an earlier
  release removed a flag served false from such a condition list, check that
  the call it deleted is not one you need.
- **Swift:** `while let item = queue.next(), <read>` served false is refused
  instead of left as `while let item = queue.next(), false`, a loop that still
  calls `next()` once with the flag key gone from the file.
- **Swift:** a flag read in a `while` condition list served true is removed
  from the list, as it already was for `if` and `guard`:
  `while <read>, let item = queue.next()` becomes
  `while let item = queue.next()` instead of `while true, let item = …`.
- **Swift:** a labelled `if` (`outer: if <read> { … } else { … }`) whose
  `break outer` sits only in the branch the removal deletes keeps the other
  branch as plain code. It used to be wrapped in `outer: do { … }`, a label
  nothing jumps to any more.

## 2.2.0

### Added

- **Java and Kotlin:** a private field the removal leaves assigned `true` or
  `false` in the constructor (`this.allowScottish = true;` in Java's only
  constructor, `allowScottish = true` in a Kotlin `init` block) is now inlined
  into its readers and removed, as one initialized at its declaration already
  was. It happens only when nothing can read the field before the assignment
  runs: no superclass, and no method of the class called, no `this` used and
  no anonymous object or class of the file constructed earlier in
  construction.
- **Java, Kotlin and Go:** a parameter of a private helper (a Java `private`
  method, a Kotlin `private fun`, a Go unexported function) is removed when
  every call now passes it the same `true` or `false` the removal wrote
  (`buildQuery(true)`): from each call and from the helper, and what it
  guarded inside is simplified, as TypeScript and JavaScript already did. In
  Go the calls are proven across every file of the package. A helper whose
  name is spelled any other way, or reachable by name from a string or a
  configuration file, is left alone.
- **Python:** a decorator gate named in `accessors`, such as
  `@waffle_flag("k")` or `@method_decorator(flag_required("k"), name="dispatch")`,
  is deleted when the flag is removed serving `true`, and a removal serving
  `false` is refused with the decorator named. Before this release the
  decorator became `@True`, which raises `TypeError` when the module is
  imported. A decorator passing more than the key, or the same call outside a
  decorator (`flag_required("k")(view)`), is refused instead of rewritten.
- **Python:** an accessor can name the index of its key argument, so
  django-waffle's `flag_is_active(request, "k")` is matched with
  `accessors: flag_is_active[1]`. Only that slot matches; a call with the key
  anywhere else is untouched. Before this release such a read was not matched
  at all and the run made no change.
- **Python:** django-waffle test pins of the removed flag (`override_flag`,
  `override_switch` and `override_sample`, as a decorator or a `with`) are
  handled like other test doubles. A pin of the kept value is deleted and its
  test stays; a test pinned to the removed value is deleted and named in the
  pull request. A pin of the removed value on a class or in a fixture refuses
  the flag, naming where it is. Before this release every pin stayed, so a test
  pinned to the removed branch failed after the merge.
- **New input `side-effect-free-calls`:** name the functions whose call does
  nothing you need, such as a getter that only returns your flag client
  (`GetClient, getClient`). A call to one that the removal left running only as
  a discard (`_ = getClient(p)` in Go, `getClient(p);` elsewhere) is deleted
  instead of kept, when every argument is a name, a literal or a member read,
  and the pull request names each one. Anything only that call used, such as
  its import, goes too. Every language.

### Changed

- **Python:** a read stored into a dict or list entry, as a Django view does
  with `context["new_checkout"] = flag_is_active(...)`, now becomes
  `context["new_checkout"] = True` instead of refusing every file of the flag.
  A read stored into an attribute (`self.enabled = <read>`) is still refused,
  and the reason now says it is an attribute.
- **Python:** a keyless wrapper may now hold locals before its `return` that
  only feed the read's arguments, such as `context = {"schema": schema}`; it
  is inlined and deleted like a one-line wrapper. A function whose `return`
  is the read but that does anything else first (a log line, a call, a
  branch) is still left alone, and the run now logs which statement stopped
  it.
- **Python:** when a removed wrapper's import would be kept as
  `import app.flags as _flags  # noqa: F401` for its module load, it is now
  deleted instead if another top-level import of the file already loads that
  module, above it or directly below it.
- **Python:** a refusal because the flag's value was left bound to a name now
  names the variable, its line and why it was not inlined.
- **Swift:** a computed property or method listed under "now returns a
  constant" is now folded into its calls and deleted when every call of it is
  in its own module and is proven to reach it, and nothing else can (no
  protocol it may implement, no override, no key path, no `@objc`, not
  `public` in a library), as a wrapper whose whole body reads the flag already
  is. Anything short of that keeps the member and every call, and it is listed
  as before.

### Fixed

- **Dart:** a test of the flag's own value,
  `expect(AppConfig.isFeatureEnabled('k'), AppConfig.enableK)`, is now deleted
  and listed in the pull request, with a `test(…)` it leaves empty. Before, it
  became `expect(true, AppConfig.enableK)`, which fails wherever that setting is
  `false`, and the pull request did not mention it.
- **A deeply nested expression in a file that mentions the key no longer ends
  the run.** A long string concatenation (a generated `docs.go` that writes a
  whole document as one constant, for one) is a tree thousands of levels deep,
  and walking it raised `RecursionError` out of the whole run, with a message
  naming neither the file nor the flag, so every flag after it was lost too.
  The file is now analysed. If a file still cannot be, only that flag is
  refused (`unsafe-rewrite`, the build goes red), the refusal names the file
  and how deep it is, and the next flag runs.
- **Python:** a removal's pull request passes `black --check` and
  `ruff format --check` in more places. The blank lines a deleted statement
  leaves are cut to what the formatters write there: two before a top-level
  definition, one inside a block, none at the start of a block or the end of
  the file. Blank lines the removal did not touch stay. A `# type: ignore`,
  `# noqa`, `# pragma: ...`, `# pyright: ignore` or `# fmt: skip` on the line
  of a folded `if` goes with the `if` instead of landing alone above the code
  it kept. A comment directly above a statement deleted after a folded
  `return` goes with that statement. A condition or call argument the
  formatter had wrapped in parentheses because it was too long goes back on
  one line once the removal shortens it enough: `if (\n    x\n):` becomes
  `if x:`.
- **TypeScript and JavaScript:** an `// eslint-disable-line` or `// NOSONAR`
  on the line of a folded `if` goes with the `if`.
- **Dart:** a declaration's value that `dart format` had moved to the line
  after its `=` goes back beside it once the removal lets the line fit, so the
  pull request passes `dart format --set-exit-if-changed`. The width is the
  `formatter: page_width` of your `analysis_options.yaml`, or 80.
- **C#:** C# 14 syntax now parses, including `extension` blocks, and so does a
  local named `partial`, `async` or `required` at the start of a statement, such
  as `partial.Uris = null;`. Before, one such file could stop key constants
  resolving across the repository. Several ordinary shapes that were also
  rejected now parse, including `#if` blocks inside initializers and an `else`
  inside a directive.
- **C#:** two C# 14 shapes that now parse are read for what they do. A write
  through `?.`, such as `fake?.Enabled = false;`, counts as a write, so it keeps
  the wrapper a test fake serves, and it keeps a method holding a field's last
  write. A lambda parameter with a modifier, as in `(ref x, y) => …`, hides a
  field of its name, so a read of it is not taken for a read of that field.
- **C#:** a flag read testing an `if` whose `else` sits inside `#if … #endif` is
  refused. That `else` now parses, and folding the `if` would have deleted it
  with the code it holds, even where it is the branch the flag leaves running.
- **Go:** `if on := client.BoolVariation(…); on {`, a read bound in an `if`
  header, is now inlined and folded. It used to make the transform engine
  abort on the file, so no pull request was opened for the flag and the
  output named no line. The same read in a `switch` header is refused with the
  file named instead.
- **Go:** when the removal strands one name of `x, err := f()` and the other
  is still read, the stranded one becomes `_` (`_, err := f()`). The flag used
  to be refused because the local was left declared and unused.
- **Go:** an unreachable tail removed after a `return` no longer leaves a
  blank line before the closing `}`, and removed code no longer leaves one
  just after an opening `{`. `gofmt` accepts both, but `gofumpt` and
  golangci-lint's `whitespace` check do not.
- **Go:** a `range` loop over a slice, array or map parameter or `var` is
  removed when the removal leaves it starting with `continue` or `break`.
  It used to be left as `for range xs { continue }`.
- **Go:** a flag is no longer refused because the code the removal deletes
  holds an `if` with an initializer, such as `if err := run(); err != nil {`
  in the removed branch or after a `return` the flag made unconditional. That
  code never ran, so nothing is lost. It used to be refused as `the fold would
  drop code that runs whatever the flag says`, which still applies to an
  initializer on the `if` that reads the flag.
- **Go:** a removal that would leave an `if` or `for` condition such as
  `strings.HasPrefix(name, "x") && false` (or `track(u) || true`) now refuses
  the flag and names the file, as TypeScript and JavaScript already do. The
  call beside the literal cannot be dropped, so the branch the flag made dead
  stayed, with everything it references, and the pull request did not mention
  it. With an operand that cannot run code, the condition folds as before.
- **Go:** a key held in a constant now folds when it is the second argument:
  OpenFeature's `client.Boolean(ctx, oldCheckout, false, evalCtx)`, or a
  wrapper you named in `accessors` that takes something else first, such as
  `flags.IsEnabled(org, oldCheckout)`. Before, only the literal key folded in
  that position, so the run made no change and said only that the file still
  named the flag.
- **Go:** a flag key declared as one entry of a `const ( … )` block now folds,
  and only that entry's line is removed. Before, a block declaring more than
  one name was skipped, so its reads stayed and the run made no change. A block
  that uses `iota` or has an entry with no value is still left alone, since
  removing one entry could change the others, and the run log now says so.
  When the removed entry had the block's longest name, run `gofmt -w` on the
  branch: the others stay padded for it.
- **Go:** a read through a call that returns `(bool, error)`, such as
  `on, err := client.BoolVariation("k", ctx, false)` with an SDK that declares
  it that way, is no longer rewritten into code that does not compile. The run
  used to write `on, err := true`, or `return true` from a function returning
  two values, and open the pull request. Such a flag is now refused
  (`unsafe-rewrite`), and the output names the file and the functions that
  read it this way, so those reads can be removed by hand.
- **Go and Python:** a key constant kept because another file names it in
  something that is not a read, such as a test seeding a store or pinning a
  setting with it, no longer keeps the reads of it. They fold, the declaration
  stays, and the pull request lists the mention that kept it. Before, the run
  made no change for that flag. In Python the reads still stay when any file
  could write the constant (`keys.NAME = …`, `setattr`, `mock.patch` and the
  like).
- **Python:** a flag read bound to a local is now inlined in a file that also
  uses Python 3.14 syntax elsewhere, an unparenthesised `except A, B:` or a
  template string `t"…"`. Before, one such line anywhere in the file refused
  the flag with a reason that did not mention it. Other syntax newer than the
  Action's Python still refuses, and the reason now says so.
- **Python:** a flag read bound to a local name (`res = client.is_enabled(…)`)
  is inlined when other functions in the same file use the same name. Before,
  the whole flag was refused with "the removal stopped part-way" as soon as a
  second function said `res`.
- **PHP:** Laravel's `abort_unless`, `abort_if`, `throw_unless` and `throw_if`
  are decided when the fold makes their condition a literal. A guard that
  passes is deleted, provided its other arguments are literals, names,
  `Foo::class` or a `new` of a class with literal arguments, so nothing with an
  effect goes with it, and never as the body of a braceless `if`. One that
  always stops becomes the call it was (`abort_unless(false, 404)` is
  `abort(404)`, `throw_if(true, new E())` is `throw new E();`). The pull request
  lists each, and says that code after a stopping guard is unreachable. A guard
  with an argument that can have an effect is left as written.
- **PHP:** Pest assertions get the same treatment PHPUnit's do. `expect(true)->toBeTrue()`
  and the other literal forms the fold made trivially true (`toBeTruthy`,
  `toBeFalse`, `toBeFalsy`, `toBe(<literal>)`, `toEqual(<literal>)`, with or
  without `->not`) are deleted, and one the fold made fail
  (`expect(true)->toBeFalse()`) is listed in the pull request as an assertion
  that can only fail. Before, both stayed with no mention.
- **PHP, Kotlin and Ruby:** a wrapper named after its own flag, such as
  `boops()` reading `enabled('boops')`, was kept by that read's key. The
  string is the flag's key, not a call by name, so the wrapper is now removed
  and its callers inlined, and the pull request no longer lists lines it
  removed itself. A string that names the wrapper anywhere else still keeps it.

## 2.1.0

### Added

- **Java and Kotlin:** a `private` field or property whose every read was in
  the removed code, such as the `private final FeatureflipClient flags;` a
  service was handed only to read the flag, is now removed, with the
  constructor parameter and statement that only set it and the argument every
  caller in the repository passed for it. When a framework may construct the
  class (a Spring stereotype, `@Inject`, `@Bean`, Lombok, reflection) or a
  caller cannot be proven, it is kept and named in the pull request instead,
  which before this release did not mention it at all. A plain Kotlin
  constructor parameter whose only read was in an `init` block the removal
  emptied is handled the same way.
- **TypeScript and JavaScript:** a JSX component that takes a boolean instead
  of a flag key can be named in `accessors` as
  `ConditionallyRender[condition?show:elseShow]`. When its condition folds to a
  literal, the element is replaced by the branch it renders, a render function
  included, so the pull request no longer keeps `condition={true}` and a dead
  subtree.
- **Go:** the pull request lists each call the removal kept running only as
  a discard (`_ = featureflags.GetClient(platform)`), which happens when a
  local that only the removed flag read used was initialized by a call. The
  call may have side effects, so it still runs; the note says to delete the
  line when the call only fetched a client or built a context for that read.
- **Swift:** a computed property or method of a type that the rewrite reduced
  to a constant (`var showInvite: Bool { !viewed && <read> }` served off
  becomes `{ false }`) is listed in the pull request under "now returns a
  constant", with the types it conforms to, other implementations of them and
  the files that call it, as C# and Java members already were. It is reported,
  not inlined.

- **Go:** a flag-keyed map entry written as a statement,
  `flags["old-checkout"] = true`, is deleted on the same evidence as one in a
  map literal: its value is a boolean agreeing with the kept branch, or the map
  is provably a flag map (a literal assigned to it, or another key assigned into
  it, is another flag of your project). One pinning the removed branch is kept
  and named in the pull request, as in a literal.
- **Go, Ruby, PHP, Swift and Dart:** a test assertion the removal turns into
  one that always passes is deleted, as it already was in C#, Java, Kotlin,
  Python, TypeScript and JavaScript, and listed in the pull request with the
  deleted mock lines. The assertions recognised are testify's
  `assert.True(t, true)`, `assert.False(t, false)` and `assert.Equal(t, b, b)`
  (and their `f` forms, and the same on `require`), RSpec's
  `expect(true).to be(true)`, `eq(true)`, `be_truthy` and `be_falsey`,
  minitest's `assert true`, `refute false` and `assert_equal true, true`,
  PHPUnit's `assertTrue`, `assertFalse`, `assertSame` and `assertEquals` on
  `$this`, `self::`, `static::` or `Assert::`, XCTest's `XCTAssertTrue`,
  `XCTAssert`, `XCTAssertFalse` and `XCTAssertEqual`, Swift Testing's
  `#expect(true)`, and package:test's `expect(true, isTrue)`,
  `expect(false, isFalse)`, `expect(b, b)` and `expect(b, equals(b))`. Only an
  assertion the removal itself produced is touched, and only one that is a
  statement of its own: one you wrote that way stays, and so does
  `ok := assert.True(t, true)`. An assertion the removal turns into one that
  always FAILS is not edited; the pull request names it so you can delete or
  rewrite the test.
- PHP: a name in `accessors` is now matched as a static call too, so with
  `accessors: active` Laravel Pennant's `Feature::active('my-flag')` folds as
  `Feature::for($user)->active('my-flag')` already did, including through a
  key constant. `Feature::someAreActive([…])`, `Feature::allAreActive([…])` and
  `Feature::inactive(…)` are left in place and reported.

- `accessors` takes Ruby predicate and bang method names such as `enabled?`
  and `is_enabled?`, so `Toggles.enabled?("my-flag")` and an Unleash-style
  `client.is_enabled?("my-flag", context)` are matched in `.rb` files and ERB
  templates. Before, a name ending in `?` failed the run at start-up. Such a
  name applies to Ruby and ERB only, and a run whose `languages` includes
  neither fails at start-up.
- A Ruby accessor named in `accessors` is also matched when it takes the key
  as a symbol, such as `Flipper.enabled?(:my_flag)` or
  `Feature.enabled?(:"my-flag")`. The SDK's own `bool_variation` still takes
  only a string.
- A Ruby flag key held in a constant declared in another file
  (`module Flags; NEW_CHECKOUT = "new-checkout"; end`, read as
  `client.bool_variation(Flags::NEW_CHECKOUT, ctx, false)`) is now resolved:
  each proven read is folded and the declaration is deleted with the last
  one. A read is proven only where nothing else in the checkout's Ruby could
  stand for the owner it names. Any other mention, a reflective use of the
  owner, or a gem's constant spelled elsewhere keeps the declaration and
  every read of it, each listed in the pull request. See "Declared in another
  file" in the README.
- **Java and Swift:** flag-keyed entries are now removed, as they already were
  in every other language. In Java that is a key/value pair of `Map.of(…)` or
  `ImmutableMap.of(…)` (including the map passed to
  `FeatureflipClient.forTesting`), a `Map.entry` argument of `Map.ofEntries`,
  a `put("old-checkout", true);` statement, and a `.put(…)` link of a builder
  chain. In Swift it is a pair of a dictionary literal, so
  `FeatureflipClient.forTesting(["old-checkout": true])` becomes
  `FeatureflipClient.forTesting([:])`. An entry set to the branch being
  removed is kept and named in the pull request, as in the other languages.

- **C#:** a key read as `nameof(Flags.Beta)` from an enum is resolved as an
  enum entry, and a key constant may be written
  `public const string Beta = nameof(Beta);`. Both were skipped before, because
  no string in the code holds the key.
- **C#:** an attribute gate named in `accessors`, such as `FeatureGate` or
  `RequireFeature`, is deleted when the flag is removed serving `true`, and a
  removal serving `false` is refused with the attribute named. An attribute
  naming a key constant no longer stops the reads beside it from folding.

### Changed

- **C# and Java:** a key constant named inside the branch the fold deletes no
  longer keeps the flag from being removed. A guard such as
  `if (!features.IsEnabled(FlagKeys.NewCheckout)) { log.Info("…", FlagKeys.NewCheckout); return; }`
  used to refuse every read in its file, because the logged constant is not a
  read. Under the treatment whose fold deletes that block, the read now folds
  and the declaration is deleted; the rewritten file is checked afterwards,
  and the flag is refused if the mention survived.
- **Kotlin, Swift, Dart and Go:** when the removal keeps a branch that
  declares a local, the branch is now flattened into the surrounding code if
  nothing else in the function uses those names. Before, Kotlin and Swift refused the
  whole flag and Dart and Go left a bare `{ … }` block.
- **Python:** code left unreachable after a `return`, `raise`, `continue` or
  `break` the removal produced is deleted, as it already was in the other
  languages.
- A bare `return` the removal leaves as the last statement of a function that
  returns nothing is deleted (not in Ruby, where it changes the return value).
- **TypeScript, JavaScript and Python:** a condition the removal reduces to
  `x && false` or `x || true` is simplified when `x` has no side effects (no
  calls or property reads).
- **Go, TypeScript, JavaScript, Python, Ruby and Swift:** parentheses the
  removal leaves around a whole `if`, `while` or similar condition are dropped
  where the language's formatter would drop them, so `gofmt`, Prettier, ruff,
  RuboCop and swift-format stay clean.
- Large TypeScript and JavaScript files are processed several times faster.
- **Java and Kotlin:** proving that a constructor parameter can be removed is
  several times faster in a large repository. It no longer reads every
  configuration and data file of the checkout to look for the class's name;
  git finds the files that spell it, and only those are read.
- A file that names the flag's key only as a segment of a package, namespace
  or import path (`package com.example.qos`, `import com.example.qos.Policy;`)
  is listed in a note of its own instead of under "still reference this
  flag". A short key that is also a package name no longer floods that
  caveat; a dotted string or code naming the key still stays in it.
- In a Dart package whose `pubspec.lock` resolves the Featureflip SDK to
  2.8.1, a plain `import 'package:featureflip/featureflip.dart';` that the
  removal leaves unused is now deleted, as it already was for 2.8.0 and
  earlier. Before, the import stayed in place on 2.8.1.

### Fixed

- **ERB:** a template with a `case` and its `when`s in separate tags is no
  longer skipped. A deleted tag now takes its whole line instead of leaving
  whitespace behind, which Rails renders the same. Plain `ERB.new` with no trim
  mode loses the blank line it rendered for that tag. A rewritten tag keeps its
  `-%>` and `<%-` and the layout of a multi-line tag.
- **Ruby:** code after a `return` the removal leaves is deleted whole. A comment
  or a final `if`/`else` used to leave part of it behind, sometimes reading a
  variable whose assignment had gone.
- **TypeScript and JavaScript:** a conditional spread no longer leaves
  `...([a])`, `...([])`, `...({})` or `...(false)`: it's spliced in or deleted,
  and a spliced-in literal keeps its order. A `.filter((x) => true)` the removal
  leaves is dropped when it's chained or its receiver is a fresh array. A
  standalone one stays, because `filter` copies and later code may rely on that.
- **C#, Java and the other languages that collapse blank lines:** a double blank
  line away from the removal stays as it was.
- **C#:** a kept branch holding `#pragma` lines is re-indented correctly.
- **TypeScript and JavaScript:** a call of a wrapper with no key that took one
  boolean argument, such as `isNew(false)`, folded to that argument instead of
  the flag's value, so a pull request could silently invert the code it kept.
  Check any such removal already merged.
- **PHP:** a Laravel Pennant write in application code, such as the
  `Feature::activate('k');` of an admin toggle, was deleted as a test double,
  which could leave one arm of an `if` empty. Only a write inside a test, a Pest
  hook or a PHPUnit `setUp` of a `*TestCase` is a test double now; any other
  stays and is listed as a remaining reference. Check any such removal already
  merged.
- **PHP:** a Pennant pin in a `beforeEach`, `beforeAll`, `setUp` or
  `setUpBeforeClass` is now decided. A pin of the kept value goes, and the hook
  with it when nothing else is left in it. A pin of the removed value means every
  test under the hook ran the removed branch, so those tests go, except any that
  pin the kept value themselves, and the hook with them. Before, the pin stayed
  and the tests under it failed, or the hook was left empty.
- **A read whose result is used as an object now refuses the flag, in every
  language.** `useFeature('k').on` folded to `true.on`, which in JavaScript is
  `undefined`, so a pull request could silently ship the opposite of the served
  value. A C# NSubstitute stub that could not be resolved folded the same way, to
  `true.Returns(v)`, which compiles and only throws when the test runs.
- A test double whose key is a constant of another file is now resolved like one
  with a literal key, in every language with double resolution. For C# that
  includes a receiver like `sutProvider.GetDependency<IFeatures>()`.
- **Kotlin:** a keyless wrapper called bare and negated inside its own class,
  as in the early-return guard `if (!enabled()) return`, is now inlined and
  the wrapper deleted. Before, the negation hid the call from the receiver
  proof, so the wrapper was kept returning the flag's value and every such
  caller was reported `receiver-unproven`.
- **Dart:** a private method or top-level function that only the removed
  branch called is now deleted, with its doc comment, and listed in the pull
  request. Before, it stayed, and `dart analyze` failed the pull request on
  `unused_element`. A private method only the deleted one called goes too.
- A flag-keyed entry (a seeded default, a test override, a registry line) is
  no longer deleted while any file still names the flag outside a comment.
  Before, a boolean entry was deleted even when no read of the flag had been
  rewritten, so the pull request's only effect was to change the value those
  reads got. The entry is now kept and listed, and when the entries were the
  only change the run could make the flag is refused (`unsafe-rewrite`) with
  the reason on the entry's file.
- **PHP, Java, C#, Dart and Kotlin:** an assertion the removal made trivially true
  is kept when it's the whole body of an `if` or a loop with no braces. Deleting
  it made the next statement run conditionally: `if (c) assertTrue(read); next();`
  became `if (c) next();`, which compiles. In Java and C# a read discarded as a
  statement in that position, in any file, did the same, and now refuses the flag.
  Check any such removal already merged.
- A TypeScript or JavaScript flag-keyed entry with an unquoted key
  (`{ oldCheckout: true }`) is now removed like a quoted one.
- The key's member of a TypeScript string-literal union is now removed, once
  nothing else names the key. Before, it stayed, and the file was listed as
  still naming the flag.
- The pull request no longer says a comment's code "is now unconditional", or
  describes behaviour "this pull request removed", while a read of the flag is
  still in place.
- A Ruby `recv&.read("k")` used as a condition now folds: to `false`, or served
  true to `recv`, which keeps the nil check. As a value it is still left alone.
- **C#:** one source file in a legacy encoding, such as a Latin-1 comment in a
  test, no longer stops every key constant in the repository from being
  resolved. Such a file is now read like any other. A UTF-16 file still can't
  be, and still makes those proofs refuse.
- **Ruby:** a key constant named by `private_constant :NAME`,
  `deprecate_constant`, `public_constant` or another symbol or string in the
  file that declares it is no longer deleted. Removing it left
  `private_constant` naming a constant that no longer exists, so loading the
  file raised `NameError`. The declaration and the reads it backs now stay,
  and the pull request lists the mention, as it already did when another file
  read the constant.
- **Kotlin and Dart:** a removal is no longer refused because the branch it
  deletes declares a variable with the same name as one a `$name` string
  template in the kept code reads. The check that catches a template left
  reading a deleted variable now looks at which declaration each template
  reads, so a declaration that goes with its dead branch no longer counts.
  A template left reading a deleted variable, or reading an outer variable of
  the same name instead, is still refused.
- **Kotlin:** removing a map's only flag-keyed entry no longer leaves a call
  that does not compile. `val overrides = mutableMapOf("k" to true)` used to
  become `val overrides = mutableMapOf()`, which cannot infer its type
  arguments. A sole entry is now deleted only where the map's type is fixed
  without it (a declaration typed as a map with type arguments, a builder with
  its own type arguments, or the argument of `FeatureflipClient.forTesting`),
  and is otherwise left in place and listed in the pull request.
- **Kotlin:** removing one flag-keyed entry from a larger map no longer
  narrows the map's type. In `val m = mutableMapOf("k" to true, "limit" to 5)`
  the value type is inferred from both entries, so with the flag's entry gone
  `m["x"] = false` stopped compiling. Such an entry is now deleted only where
  the map's type is fixed (the same three places as a sole entry) or where
  every entry maps a plain string to `true` or `false`, and only from the
  standard map builders, so a function taking two `Pair` arguments no longer
  loses one.
- A `directories` entry relative to the checkout, which is how a workflow
  normally sets it and what the default `.` is, now gets the same result as an
  absolute path. Before, a C# file's project could not be found from a
  relative path, so an unpublished project was treated as published and the
  removal of a gate's interface and constructor parameters stopped short.
- In C# and Java, a file that does not parse now stops a read of a key constant
  only if it could be on that reader's supertype chain. Before, one unrelated
  file stopped every such read in any class with a base type, across the
  repository, reported as `import-unresolved`.
- **PHP:** a static wrapper such as `Features::telegram()` was not inlined
  when any other class had a method of the same name, which is the normal case
  for an Eloquent relation. Only a call through its class reaches a static
  method, so its callers are now folded; a call of the shared name that cannot
  be told apart from it, such as `$model->telegram()`, is still left and
  named in the pull request.
- A C# target-typed `new(…)` is no longer mistaken for a call to a constructor
  when a literal before its first named argument rules that constructor out,
  so an unrelated `new(1, name: x)` no longer keeps a gate's constructor
  parameter.
- A stranded `require` of a local CommonJS module that only declares and exports
  is now deleted, as an ES import of such a module already was, and so is one
  whose load another top-level `require` in the file still makes.
- Deleting an argument at the end of a line no longer leaves a trailing space
  on that line.
- A Ruby key constant kept because another file reaches its owner no longer keeps
  the reads beside it, unless a file spells `const_set` or `remove_const`, which
  could replace the constant. Before, a Slim view naming a concern meant no diff
  at all, which in a Rails app was most key constants.
- A Java or Kotlin wrapper's own unit test, one that asserts on the member
  through a real instance of its class, now goes with the member. Before, it
  was folded to an assertion on a literal such as
  `assertThat(true).isEqualTo(toggleState)`, and a parameterised one failed for
  the row of the removed value.
- An assertion with a string-literal message is now handled in every language,
  as testify's already was: `assert true, "m"` is deleted, and `assert false, "m"`
  is named in the pull request. Before, only the form with no message was, so one
  that could only fail shipped unnamed. Rails' `assert_not` is handled too.
- A Java or Kotlin parameterised test that stubs a `true` or `false` literal is
  now decided like any other test, since a literal holds in every row. Before,
  it was left as it was and could block the removal of its wrapper. A stub of
  the test's own parameter is still left alone.
- **Dart:** the lines a removal deletes no longer leave a blank line just
  above a `}` or two blank lines in a row, which `dart format
  --set-exit-if-changed` rejects. Both came from deleting a statement that
  could no longer run, or an import left unused, next to a blank line.
- **PHP and Python:** a flag read in a server-side template, such as a Twig
  `{% if isFeatureEnabled('loans') %}` or a Django `{% flag "old-checkout" %}`,
  is now listed in the pull request among the files that still reference the
  flag. The Action does not rewrite templates, and it used to say nothing about
  them, so a pull request could present the removal as complete while the
  template kept reading a flag that no longer exists. A flag-keyed entry (a
  PHP `'loans' => true` default, for one) is now kept while a template still
  names the key, as it already was for a `.php` file. `.twig`, `.latte`,
  `.tpl`, `.volt`, `.j2`, `.jinja` and `.jinja2` files are checked for the key,
  and `.html` and `.htm` files only when it sits inside a `{% %}` or `{{ }}`
  tag, so a static page that mentions it stays quiet.
- A removal in a large file no longer takes minutes. Cleaning up the
  variables and imports a removal leaves unused re-read the whole file for
  every local in it, so its time grew with the square of the file's length,
  and with the cube in PHP: one flag read in a 2,000-line PHP controller took
  about ten minutes per treatment. It now takes a few seconds, and the
  changes it makes are the same.
- **Dart:** a removal in a large Flutter app no longer takes minutes per
  flag. Cleaning up what it left unused re-read the file once for every name
  an imported library declares, re-read a function once for every local in
  it, and re-read each imported library once for every file importing it.
  Each is now read once, and the changes are the same.
- A mockito-kotlin `whenever(…) doReturn true` is now resolved like
  `whenever(…).thenReturn(true)`. Before, the stub stayed, so a test could go on
  asserting the removed branch, or the whole flag was refused.
- Sinon's keyed stub of a read, `stub.withArgs('k').returns(true)`, is now
  resolved. Before, it stayed, so a test could go on asserting the removed branch.
- In a repository mixing Java and Kotlin, a test in one language that stubs a
  read in the other is now resolved. Before, the whole flag was refused.
- Kotlin stubs inside minutest, Spek and Kotest tests are now resolved, and so
  are stubs in any other lambda of a test. A stub of the removed value in a
  `context`'s `before` takes the whole context with it. Before, the whole flag
  was refused.
- RSpec and Mocha stubs of a Ruby wrapper are now resolved when the stub stands
  on the wrapper's own class. A stub of the kept value is deleted, and a test
  or nested `context` stubbing the removed value goes with it. Before, any stub
  left the wrapper and its callers in place, with only its body folded.
- `unittest.mock` patches of a Python function wrapper are now resolved when
  they state their answer: `@patch(…, return_value=…)`, `with patch(…)` and
  `mocker.patch(…)`. A patch of the kept value goes with the parameter it
  injects, and a test patching the removed value goes with it. Before, any patch
  left the wrapper and its callers in place, with only its body folded.
- Laravel Pennant's `Feature::activate('k')` and `Feature::deactivate('k')` in a
  PHP test are now resolved. One setting the kept value is deleted, and a test
  setting the removed value goes with it. Before, the line stayed, naming a flag
  that no longer exists.
- A stub of another method of a Ruby wrapper's class no longer keeps the wrapper.
- **Java and Kotlin:** a configuration or data file the Action cannot read now
  keeps a constructor parameter in place, named in the pull request. Before,
  such a file was skipped as if it did not name the class, though it could be
  the bean definition or service entry that constructs it.
- A spec title spelling a Ruby wrapper (`describe ".on?" do`) no longer keeps it.
- A data file in a legacy encoding no longer counts as naming every wrapper and
  key constant in the repository. It still does if it spells the name.
- A Java or Kotlin test class whose last test a removal deleted now goes, with
  its file when nothing else is declared there, and so does an emptied `@Nested`
  class. Before, it stayed with only its mock fields, or an empty body. A class
  that extends or implements anything, or that anything else names, stays.
- Deleting a Java import group whole no longer leaves two blank lines in a row.
- A Java or Kotlin test title that names the kept branch by the flag's key now
  loses that condition, as a TypeScript title does: `@DisplayName("…")`, a Kotlin
  backtick name, and a Kotest, Spek or minutest `test("…")`. The file then no
  longer names the key, so it is no longer listed as left unprocessed.
- **TypeScript and JavaScript:** a removal that would leave a condition such as
  `if (req.path() !== "/health" && false)` is now refused instead of opening a
  pull request. ESLint's recommended `no-constant-condition` rule fails on
  that condition, and it cannot be simplified without dropping the call, so
  the pull request would have failed your lint. The same applies to
  `|| true`, and to `while`, `for` and `do` loops.
- **PHP:** the README now says that a Laravel Blade view is not rewritten. A
  view that reads the flag was already left untouched and listed under "still
  reference this flag", but nothing said so.
- **PHP:** a `use` stranded by a removal stayed when the file had a variable
  with the same name in another case, such as `use App\\Entity\\Tag;` beside
  `$tag`. A `use` never binds a variable, so the import is now removed.

## 2.0.0

This is a new major version, so `@v1` stays on 1.19.0. Change
`featureflip-flag-cleanup-action@v1` to `@v2` in your workflow to get this
release and the ones after it. The CircleCI orb moves to 2.0.0 for the same
reason: its default image is now `:v2`.

### Changed

- The transform engine's lines in the job log (`File: … with N rewrites`,
  `Rewrites used the following rules: …`) are now labelled
  `featureflip.engine` instead of `polyglot_piranha`. If a log filter of yours
  matches the old name, update it.
- **Breaking:** the outcome reported when the transform engine rejects its own
  rewrite is now `[engine-error]`, renamed from `[piranha-error]`. It still
  fails the run with exit code `1`. Update any script or log search that
  matches the old label.

### Fixed

- **C#:** a few values were given the wrong static type when proving a removal
  safe, which could let a removal through that the C# compiler binds
  differently: `list.ToArray()` (an array, not the list), a call that no
  method of your type with that name can take (an extension method binds
  instead), and a local declared after a label (`L: object o = …;`), which
  hides a field of the same name like any local.

- **C#:** a setting of an options class shared with other settings is no
  longer kept by its binding when the section is held in a local
  (`var section = configuration.GetSection(…)`), when names are qualified by
  the class's namespace, or when a `PostConfigure<T>(o => …)` sets the other
  settings from subsections of other names.

## 1.19.0

### Added

- **TypeScript and JavaScript:** when the removal leaves every use of a
  component in the file passing the same `true` or `false` to a prop
  (`<Row showExpiry={true} />`), the prop is removed: from each element, from
  the component's destructured parameter and from its props type, and what it
  guarded inside the component is simplified. This applies to a component that
  is not exported and is used only as a JSX element in its own file, whose
  props type is its own. A prop that already received that literal before the
  run is left alone.
- **TypeScript and JavaScript:** a prop the removal leaves unread inside such
  a component (`showExpiry && isExpired(expiresAt)` folding to `false` leaves
  `expiresAt` passed and never used) is removed the same way: from each
  element, the destructured parameter and the props type. A value passed to
  it that could do work (a call) keeps the prop.
- **TypeScript and JavaScript:** removing a prop every element passes as the
  same `true` or `false` now reaches an exported component, when every file
  that renders it imports it by name from the file that declares it and does
  nothing else with it. The prop goes from the component and from every
  element, in each of those files. A component that is re-exported, imported
  under another name or as a namespace, or mentioned any other way is left
  alone.
- **TypeScript and JavaScript:** a parameter of a function that is not
  exported and is only ever called by name in its own file is removed when
  every call now passes it the same `true` or `false` the removal wrote
  (`formatRow(name, true)`): from each call and from the function, and what
  it guarded inside is simplified. A parameter the removal leaves unread in
  such a function goes the same way, with the value each call passed for it,
  unless a call passes something that could do work.
- **C#, Java, Kotlin, Python, TypeScript and JavaScript:** a test assertion
  the removal turns into one that always passes (`Assert.True(true)`,
  `assertTrue(true)`, `expect(true).toBe(true)`, `assert True`) is deleted,
  and listed in the pull request with the deleted mock lines. Only an
  assertion the removal itself produced is touched: one you wrote that way
  stays. An assertion the removal turns into one that always FAILS
  (`Assert.True(false)`) is not edited; the pull request names it so you can
  delete or rewrite the test.

### Changed

- A comment directly above a statement the removal deleted outright (an
  inlined declaration, a guard of the removed branch) no longer stays behind
  unmentioned. When it describes the flag's state ("while the flag is off")
  it is deleted with the statement; otherwise it is listed under "comments
  describe behaviour this pull request removed". A comment separated from the
  statement by a blank line, a doc comment, and one that may also describe
  the next statement are left alone.
- A comment that says "the flag" or names a local the removal inlined away
  is now reported when it sits above the changed code in the same block, not
  only on or directly above the changed line. Nothing is edited.
- **TypeScript and JavaScript:** a file whose only mention of the removed
  flag's key is a string element of an array that also holds a computed
  value, such as a query cache key `['scheduled-changes', orgId] as const`,
  is now listed in its own informational group in the pull request body
  instead of under "still reference this flag". Nothing is rewritten. A list
  of nothing but string keys, an array handed straight to a call, and a
  template string still get the warning.

### Fixed

- **C#:** a string a test passes to a private helper that only binds it as a
  parameter of interpolated SQL (`ExecuteSqlAsync($"… {payloadJson} …")`) no
  longer keeps an option of the same name in place, even in a file that
  compares strings ignoring case.

- **C#:** an options class that declares a constant other than a string
  (`public const long MaxBytes = 64 * 1024;`) no longer keeps its removed
  setting in place, when the constant's value is only literals and operators.

- **C#:** a Terraform file that names a removed type or options class only
  in a comment no longer keeps it. The comment is listed in the pull request
  with the other prose. A name in a value or a heredoc still keeps it.

- **C#:** a read through a local created as a class of yours that derives
  from a library class (`using var factory = new MyAppFactory(); …
  factory.Gate.Enabled`) no longer counts as possibly going through a member
  the library class supplies, when the member read is one your class
  declares. Before, it kept a gate family's options setting in place.

- **C#:** a configuration key of another section that ends in a removed
  option's name (`configuration.GetValue("Quartz:Enabled", true)`, the option
  bound to section `Scheduled`) no longer keeps that option and its
  configuration key.

- **C#:** a string that matches a removed option's name (for example
  `nameof(Feature.Enabled)`) no longer keeps that option and its
  configuration key. This applies when the string is in a file whose every
  by-name lookup goes through `typeof(T)` of an unrelated type, or passes only
  constants that name something else (`Entry(e).Property(nameof(E.Date))`).

- Every file path in a pull request body, in a dry run's diff and in the
  run's report is now written relative to the repository root. A run over
  several directories used to mix three spellings (from the root, from the
  swept directory, and absolute), and a dry-run diff carried absolute headers
  that `git apply` rejects; it now applies from the checkout root.
- A file whose every comment naming the flag is already listed under what
  that comment describes is no longer listed again, with no lines under it,
  under "mention this flag only in comments".
- **TypeScript and JavaScript:** in a file holding JSX, a named import the
  removal left unused is now removed even when its `import { … }` keeps other
  names, if the file's compiler config sets `"jsx": "react-jsx"` or
  `"react-jsxdev"` and the file has no `@jsx` pragma. It used to be kept,
  which fails the build under `noUnusedLocals`. Under the classic runtime, or
  when the runtime cannot be told, such imports are still kept, since an
  element can call one of them without naming it.
- **C#:** a `typeof(X)` no longer keeps `X`'s constructor parameter when every
  value made from it in its file only reads names, flags and attributes. That
  holds through private fields, loops, LINQ lambdas, method groups and private
  helpers, as in a structural test over a `private static readonly Type[]` of
  controllers that checks each one's attributes. Anything that could construct
  the class or hand the value elsewhere still keeps it.

- **C#:** a target-typed `new(…)` that passes a literal where a constructor
  takes a class no literal converts to (a class or struct of your repository
  with no conversion operator, or a framework type such as `TimeProvider`,
  `HttpClient` or `ILogger<T>`) is no longer taken for a possible call to it.
  `new(null, 1)` beside a constructor taking `(IGate gate, TimeProvider
  clock)` used to keep the whole gate family's leftovers.

- **C#:** a constructor parameter is no longer kept just because your
  repository has another type of the same name in another namespace (two
  `OrdersController`s, say). Each spelling of the name is looked up
  the way C# does, through the file's namespaces, `using` directives,
  global usings and `<Using>` items, and spellings of the other type are
  left alone. A target-typed `new(…)` is looked up from the type its
  context spells (`private OrdersController Make() => new(…)`). A spelling
  that could name either still keeps the parameter.

- **C#, Kotlin, Swift, Go, Ruby and Python:** an inlined local whose
  declaration sat directly under a comment no longer leaves its `;` at the
  end of that comment (`// Read once per run.;`).
- **C#, Java, TypeScript and JavaScript:** a kept branch that declares a
  local is now unwrapped into the surrounding code, as a branch without one
  already was, when nothing else in the enclosing method or function uses
  that name. It used to stay as a bare `{ … }` block. A branch holding a
  `using` declaration keeps its block, since the block decides when the
  resource is disposed.
- **TypeScript and JavaScript:** a destructured name the removal left unused
  is dropped from its pattern when the pattern keeps another name
  (`const { orgId, tab } = useParams()` becomes `const { tab } =
  useParams()`). When it was the pattern's only name and the value is a
  call, the call is kept as a statement, as it already was for
  `const orgId = useParams()`; a type argument that spells the name
  (`useParams<{ orgId: string }>()`) no longer keeps the whole declaration.

- **C#:** a test host's registration through its own helper,
  `Replace<IGate>(services, new StubGate(enabled: true))`, now goes with the
  gate family when the fake is built from literals by a constructor that only
  stores them, also inside a lambda. When the family's leftovers are kept,
  the pull request now lists every reason, not only the first one found.

- **C#:** a test whose only subject is the removed gate's type, every
  statement an assertion naming it in `typeof(…)` (for example, that a class's
  constructors never take the gate), is now deleted with the gate family and
  listed in the pull request. Before, it kept the family's empty interface and
  classes in place.

- **C#:** a test class whose every test the removal deleted is now deleted
  too, with its file when nothing else is declared in it, even when the gate
  family's other leftovers are kept. Before, the pull request shipped the
  empty class. A class with an attribute, a base class or another part is
  kept.

- **C#:** a private helper's parameter of the removed gate's interface that
  only registers it (`services.AddScoped(_ => gate);`) is now removed with
  those registrations and every caller's argument, and the test doubles passed
  for it then go with the gate family. Before, it kept the family's empty
  interface and classes in place. A named argument (`gate: mock.Object`) no
  longer keeps a test double either.

- **C#:** a static helper's parameter of the removed gate's interface that the
  removal left unread is now removed, together with the argument every caller
  passes for it. The field or constructor parameter that a caller passed in
  then goes with the rest of the gate family. Before, those leftovers kept the
  family's empty interface and classes in place.

- **C#:** a gate family's leftovers now also go when they reach a primary
  constructor (`class Job(IGate gate, …)` whose `gate` the removal left
  unread), a test local built as a fake and only passed to such a
  constructor, or a test harness's public auto-property holding a fake that no
  other file names.

- **C#:** `attributes.Add(new(…))` on a local `List<T>` (declared, `var` from
  a method of the same class, or `var rows = new List<T>()`, also from inside
  a loop or lambda) is read as creating a `T`, so it no longer
  counts as a possible call to an unrelated constructor. Neither does a
  property initializer `public HashSet<string> Names { get; } = new(comparer);`,
  which creates the property's type.

- **C#:** a test's Moq field built by a target-typed `new()`
  (`private readonly Mock<IGate> _gate = new();`) now counts as a double of the
  gate, like one built with `new Mock<IGate>()`. Before, it kept the gate
  family's empty interface and classes in place.

- **C#:** a statement that only asks the container for the removed gate's
  interface, `scope.ServiceProvider.GetRequiredService<IGate>();` (what the
  removal leaves of `var gate = …` once nothing reads `gate`), now goes with the
  gate family. Before, it kept the family's empty interface and classes in
  place. The container then no longer creates the gate at that point.

## 1.18.1

### Fixed

- A Featureflip organization that is read-only because it is over its plan's
  limits is no longer reported as a token problem. When linking a removal PR
  to its flag is refused for that reason, the run says so once, stops trying to
  link for the rest of the run, and the PRs open as usual.

## 1.18.0

### Fixed

- **C#:** more of the constructor parameters a removal leaves typed as a
  deleted interface are now removed instead of kept with a finding. A
  target-typed `new(…)` elsewhere is no longer taken for a possible caller
  when it passes a `const` of a built-in type where that constructor takes
  the interface, or when its own type is clear from where it stands: assigned
  to a local, parameter, array element or `List<T>` element of a declared
  type, returned from an operator or conversion operator, or set by an index
  initializer of a `Dictionary<K, V>` or `List<T>`.

- **C#:** the gate class's own unit test, which builds the class and reads
  the member (`var gate = new FeatureflipGate(client); Assert.Equal(flagValue,
  gate.IsEnabled);`), is now deleted with the member, as a test fake's test
  is. Before, the read was replaced with the kept value, leaving
  `Assert.Equal(flagValue, true)`: an analyzer error that broke the build, and
  a failing row. Reads through the class outside test methods are still
  replaced.

- **C#:** a test helper whose `bool` parameter defaults to the value being
  removed, called somewhere without an argument, is now left as it is and
  your gate kept. Such a call never chose the removed value and may depend on
  it, so rebuilding it with the kept value could leave a failing test. Before,
  the call ran with the kept value and was listed for review. A test that
  passes the removed value itself to a public helper is now deleted, as for a
  private one.

- **C#:** a read of a member named like your gate's, through a value whose
  type can't be a gate, no longer keeps the gate in a file that also holds
  one. The value's type is followed through locals, your types' declared
  fields, properties and methods (base classes included), `new`, `await`,
  and the LINQ and EF Core operators that keep their source's element type
  (`(await h.Context.Subscriptions.SingleAsync(s => …)).IsEnabled`). A
  projection such as `Select`, `dynamic`, or an extension method of the
  operator's name in your code still keeps it.

- **C#:** a string naming the gate's member passed to a private helper of
  the same class, which only uses it as a key into such a value
  (`ex.Errors[field]`) or in a test framework's value assertion, no longer
  keeps your gate.

- **C#:** a test that builds its fake at the removed value and switches it
  to the kept one halfway (`var gate = new StubGate(enabled: false); …
  gate.Enabled = true;`) now loses its removed-value half. The fake is built
  with the kept value, and a local built from it in between, such as
  `var job = new Job(gate, …)`, stays, as does one read from a property that
  only reads a field or throws (`factory.TenantContext`). The other way round, a fake built at
  the kept value and switched to the removed one (`var stub = new
  StubGate(true); … stub.Enabled = false; …`), loses the write and what
  follows it, as a fake set up in a field already did. Before, any
  construction in such a test kept the gate.

- **C#:** a constructor argument that builds a class whose constructors only
  assign their parameters (`new StubGate(enabled: true)`) no longer keeps an
  unread constructor parameter. Before, such an argument counted as one that
  may do work.

- **C#:** a private test helper whose `bool` parameter builds a test fake and
  is also passed on to a public static helper building the same fake
  (`TestExpiry.Create(ctx, expiration: gateOn)`) is now pinned. That argument
  takes the kept value, which the public helper's own rebuild then removes.
  Before, the second use of the parameter kept your gate.

- **C#:** a statement whose comment or string happens to hold a mocking
  word ("checked every tick", `"Returns"`) is no longer taken for a mock's
  setup. Before, a gate read in it kept your gate as a test double.

- **C#:** a string naming the gate's member in a file that holds the gate no
  longer keeps it when it is only part of an exception thrown with nothing
  but constants (`throw new ValidationException(new[] { new
  ValidationFailure("IsEnabled", "IsEnabled is required.") })`). A by-name
  lookup's own name argument still counts.

- **C#:** a mock whose name a lambda's body also reads in the same file
  (`services.AddScoped(_ => gate)` in a helper) is now resolved. Before, its
  `Setup` lines stayed and kept your gate.

- **C#:** a test class whose constructor only stubs the kept value
  (`public Tests() => _gate.SetupGet(g => g.IsEnabled).Returns(true);`) now
  loses that constructor, when it is the class's only one. Before, the stub
  kept your gate.

- **C#:** a test phase run at the removed value is now cut even when it
  builds an object whose initializer sets a member named like something the
  rest of the test reads (`new HttpRequestMessage(…) { Content = … }`, then
  `res.Content`). Before, the whole test stayed and kept your gate.

- **C#:** a string naming the gate's member passed to a test framework's
  value assertion (`Assert.Contains("IsEnabled", ex.Errors.Keys)`,
  `Assert.Equal`, `Assert.AreEqual`, …) no longer keeps your gate, when
  `Assert` can only be the framework's class.

- **C#:** a gate read through a primary-constructor parameter of a class
  that implements a library interface (`class Job(IGate gate) : IJob`) is
  now proven. Before, the library base was taken to maybe declare a member
  of the parameter's name, and the read kept your gate. A library base spelled
  like a class (`JobBase`, `IOException`) still does.

- **C#:** a file is no longer taken to reach a gate just because it calls
  some `Create(…)` when a static helper of that name returns something
  holding the gate (`TestProtectors.Create()`). Such a static member is
  reached only through its class's name, which the file would spell. An
  instance or extension method of the name, or a `using static`, still
  counts.

- **C#:** a test harness from a static factory that returns its own class
  (`using var h = Harness.Create();`) is now typed like `new Harness()`, so
  a fake's knob written through it (`h.Gate.Enabled = false`) is resolved.
  Before, the write kept your gate.

- **C#:** fewer target-typed `new(…)` calls elsewhere keep an unread
  constructor parameter. One in a project that can't reference the class no
  longer counts for a primary constructor either, nor does one passing a
  literal (`new(Limits.Projects, 1, 3)`) where the constructor takes an
  interface your code declares. Before, either kept the parameter.

- **C#:** a constructor parameter of a type the removal deletes is now
  removed when some file builds a class with a target-typed `new(…)` in a
  conditional whose other branch is `null`, `default` or another `new(…)`
  (`dto is null ? null : new(dto.Id, …)`). Before, that `new(…)` kept the
  parameter, whatever class it built.

- **C#:** a public instance helper of a `sealed` test class whose `bool`
  parameter builds a test fake (`h.CreateHandler(planGated: true)` on a
  harness from `using var h = Harness.Create()`) is now rebuilt like a public
  static one. The fake is built with the kept value, the parameter and every
  argument go, and each test that passed the removed value is listed for
  review. Calls on another class's method of the same name are left alone. A
  `<paramref>` naming the parameter in either kind of helper's doc comment
  becomes `<c>…</c>` instead of keeping your gate.

- **C#:** a pinned test helper whose every call keeps its test (each passes
  the kept value, or the default rebuilds it) is now edited. Before, its
  parameter, arguments and fake stayed as they were, and the fake kept your
  gate's member.

- **C#:** more of an emptied gate family's leftovers are now removed instead
  of keeping the interface and its fakes in place:
  - a test fake that also serves other gates (`class OnGate : IGateA, IGateB`)
    loses the removed gate's interface from its base list, and its
    registration for that interface goes;
  - two private fakes of the same name nested in different test classes both
    go;
  - a registration whose factory passes only literals
    (`services.AddScoped<IGate>(_ => new FixedGate(true))`) goes;
  - a `new(…)` whose context names the consumer being rebuilt (`Handler
    Make() => new(…)`) loses its argument like `new Handler(…)`;
  - a C# file of a project that cannot see yours, which does not parse or
    builds things with `new(…)`, no longer keeps a constructor parameter.

- **C#:** a private static test helper whose `bool` parameter builds a test
  fake no longer keeps your gate just because its body calls another method of
  the same name on a value. `BuildServiceProvider(…, bool planGated = false)`
  ending in `return services.BuildServiceProvider();` is now pinned like any
  other helper.

- **C#:** a test whose call to a pinned private helper gets the value being
  removed only through the parameter's default (`BuildServiceProvider(cs)` with
  `planGated = false`) is no longer deleted. It runs with the kept value, and
  the pull request lists it for review, as for a public helper. A call that
  passes the removed value explicitly still deletes its test.

- **C#:** a read through a dependency-injection lookup used directly
  (`Assert.True(sp.GetRequiredService<IGate>().IsEnabled)`) is now rewritten
  like one through a `var` it initializes, instead of keeping your gate. Lookup
  reads also stay proven in a repository where some C# file does not parse
  but only *calls* `GetRequiredService<…>()`. Before, any such file spelling the
  name switched the proof off for every file.

- A request to the Featureflip or GitHub API that stalls or drops no longer
  fails the run on its own. Each read now waits up to 30 seconds for an answer
  rather than 5, and one that times out or loses its connection is tried again
  twice, after 1 and then 4 seconds. A write is never repeated, since one that
  timed out may still have landed. An error the API answered with is reported
  as before.

- A symlink that points at itself, or into a loop of links, no longer stops
  the run. A checkout holding one (`node_modules -> node_modules`, say) failed
  every flag with `Symlink loop from …` when the link had no file extension or
  a source one. Such a link names no file, so it is now skipped like any other
  file nothing can read.

- **C#:** a wrapper member could be removed while a controller still read it
  through MVC's `ViewBag`. `ViewBag` is a library member typed `dynamic`, so a
  file that stored your gate in it (`ViewBag.Gate = _gate;`) could hand it to
  another controller that read `ViewBag.Gate.IsEnabled` while spelling none of
  your gate's types. That read was not counted. Now it is judged like one in
  a file that names your gate. This covers a read inside a class with a
  library class among its bases (directly or through bases of your own, a
  class nested in one included) whose receiver may start at an inherited
  member. It also covers a read anywhere through a member such a class of
  yours inherits (`_inner.ViewBag…`, `new HomeController().ViewBag…`, but
  not `_db.Flags…` when your context declares `Flags`). A read through a
  lambda's parameter or a declared variable of another type is cleared as
  before, and so is a base named like an interface (`I` and a capital).

## 1.17.0

### New

- **TypeScript and TSX:** OpenFeature's React SDK. `useBooleanFlagValue("KEY",
  default)` from `@openfeature/react-sdk` is removed like `useFeatureFlag`,
  including through a key constant, a key imported from another file, and a
  hook of your own that wraps it. `client.getBooleanValue("KEY", default)` is
  removed in a file importing `@openfeature/react-sdk` when `client` is what
  that file got from `useOpenFeatureClient()`, as it already was in a file
  importing `@openfeature/web-sdk`. A client from one of your own modules is
  left alone there, since it may be a server client. A file that also mentions any other `@openfeature/…`
  package, a server client included, is still left alone. `useBooleanFlagDetails`
  and `useFlag` return details rather than a value and are not rewritten. The
  import a removal strands is kept as `import "@openfeature/react-sdk";` unless
  you list the package in `side-effect-free-modules`.

- **TypeScript and JavaScript:** a value the removal shortened goes back onto
  the line of its `=` or `:` once it fits. `const pollEnabled =\n
  onboardingEnabled && !dismissed;` comes out as `const pollEnabled =
  !dismissed;`, and the same goes for an assignment, an object property and a
  class field. A JSX element written over several lines goes back onto its
  tag's line the same way: `<Provider\n  flags={{ a: true, b: false }}\n>`
  with `b` removed becomes `<Provider flags={{ a: true }}>`. Only a layout the
  line's length needed is joined: a value you wrapped although it fit, one
  that still spans lines, and one with a comment where it breaks are left as
  they are. The width is the one the list joins use.
- **TSX and JavaScript:** a fragment the removal leaves directly inside
  another fragment or an HTML element, as `{flag && (<>…</>)}` folds to, is
  replaced by its children, re-indented. Under a component (`<Menu>`), a
  fragment holding text, and a `React.Fragment` with a `key` stay as they
  are, as do `<option>`, `<textarea>` and `<title>`.

- **TypeScript and JavaScript:** a JSX element whose attributes the removal
  deleted no longer leaves its `>` on a line of its own. When an emptied or
  default-equal prop is dropped from an element written one attribute per
  line, `<TestProvider\n  flags={{}}\n>` comes out as `<TestProvider>`,
  and `<Panel\n  a={1}\n  b\n/>` with `b` removed as `<Panel a={1} />`.
  The conditions are the ones the parameter and argument lists follow: every
  attribute left on one line, no comment inside the element, and a joined
  line that fits your Prettier `printWidth`, your `.editorconfig`
  `max_line_length`, or, with neither, the file's longest line. A Prettier
  configuration that sets `singleAttributePerLine` now joins nothing, lists
  included.
- **TypeScript and JavaScript:** an argument equal to the callee's default is
  now left out when the callee is a test helper declared inside a block, such
  as `const renderWithProviders = (ui, flags = {}) => …` inside
  `describe(…, () => { … })`. `renderWithProviders(<Page />, {})` comes out
  as `renderWithProviders(<Page />)`. The helper must be bound once, to a
  function, in a block that encloses the call, and never re-assigned. An
  unexported top-level `let` helper is followed the same way as a `const`.
- **Every language:** a file that names the flag's key only as a URL path
  segment in a string, such as
  `` fetch(`/environments/${id}/scheduled-changes`) `` or
  `[HttpPost("{id}/scheduled-changes")]`, is now listed in its own ℹ️
  paragraph of the pull request instead of under "still reference this
  flag". An endpoint named after its feature used to make a complete
  removal look unfinished. Nothing about what is rewritten changes.
- **Every language:** when `directories` leaves part of the checkout out,
  the pull request now names the files there that also mention the flag,
  in an ℹ️ paragraph ("N file(s) outside the swept directories also name
  this flag; not examined"). Before, a script or `README` outside the
  configured directories that still named the key went unmentioned, and the
  pull request read as if nothing was left. Nothing outside `directories` is
  edited.
- **C#:** a test fake whose one constructor stores its `bool` argument in the
  knob its member reads (`public StubGate(bool enabled) => Enabled = enabled;`)
  no longer refuses its gate family as `sibling-not-inert`. Each construction
  is judged by its argument like any other knob setting: `new StubGate(true)`
  with the kept value stays, a test building it with the removed value is
  deleted, and a construction passing a variable keeps the wrapper.
- **Every language:** a comment beside the change that describes the branch
  the removal kept ("the member lookup only runs while the flag is on", when
  the flag serves `true`) is now listed in its own ℹ️ paragraph, since its
  condition is gone and the code it describes now always runs. It used to
  sit in the general list of flag-state comments, or, in a comment of
  several lines where another line named the flag, not be listed at all.
  Comments are still never edited.

- **TypeScript and JavaScript:** a new input, `side-effect-free-modules`,
  takes module specifiers whose load does nothing, spelled exactly as your
  imports spell them (`@/lib/featureflip, ./keys`). An import the removal
  left with nothing to import is deleted instead of being kept as a bare
  `import "…";`, and a CommonJS `require` likewise. Since this rests on your
  word rather than a proof, the pull request names each import deleted this
  way. The default is empty, which changes nothing.

### Fixed

- **C#:** a `[Theory]` writing its own `bool` parameter to a test fake's knob
  (`_gate.Enabled = on;`, the rows saying `on`) no longer keeps the gate. Each
  row passing the value being removed is deleted, the column and the
  parameter go with the write, and a theory left with no row goes whole.

- **C#:** a public static test helper whose `bool` parameter builds a test
  fake, called from other files (`TestExpiry.Create(ctx, expiration: false)`,
  `TestExpiry.Off(ctx)`), no longer keeps the gate. The fake is built with the
  kept value, the parameter and every call's argument go, and no test is
  deleted: each one that passed the value being removed is listed in the pull
  request for review.

- **C#:** a receiver read with a member none of your gate's types declares
  is proven no gate even when its type comes from a library
  (`var config = await response.Content.ReadFromJsonAsync<Dto>()`) or an
  untyped lambda parameter (`c => c.IsEnabled && c.Strategy == 1`), and when
  that member is passed as an argument (`Assert.Equal(key, config.Key)`) or
  compared with `==`/`!=`. These assume no library hands one of your types
  back as `dynamic`, as the per-member proof already did. The argument and
  comparison cases also require that no file of yours declares or calls a
  method of that name. A `foreach` variable is judged like any other local; any
  `foreach` in a member used to leave its name unproven.

- **C#:** a read through a receiver also read with a member none of your gate's
  types declares is proven again in a repository where some C# file does not
  parse, unless that file may declare one of the types or a type they inherit
  from. A `dynamic` in a comment or a string no longer counts as one, and a
  file outside every project no longer counts just because some project
  compiles a file from outside its own folder.

- **TypeScript and JavaScript:** in a file importing `@openfeature/web-sdk`,
  a `getBooleanValue` read on a client imported from one of your own modules
  was rewritten too. If that client was a server client, its read was a
  promise, and the result (`true.then(...)`) failed at runtime. The read is
  now rewritten only when the same file binds the client to
  `OpenFeature.getClient()`, with `OpenFeature` imported from
  `@openfeature/web-sdk` under that name. Other reads are left alone, and the
  pull request names the file as still referencing the flag.

- **C#:** one test or method that names your gate's interface no longer makes
  every unrelated `IsEnabled` in the same file block the gate's removal. Each
  member is judged on its own text: one that names nothing leading to the
  gate (an Entity Framework row's `config.IsEnabled`, say) is not counted.
  A file of your repository outside every project (a test fixture, say) no
  longer counts for whether the repository uses `dynamic`.

- **C#:** two ways a wrapper member could be removed while a file still read
  it. A file that spelled none of your gate's types could take one from a
  member typed `dynamic` in another file (`var x = D.Get(); x.IsEnabled`), or
  call a static wrapper's member by its bare name under a `global using
  static` (or a project `<Using Static="true">` item). Such a read was not
  counted, and the removal broke the build. A member typed `dynamic` now
  counts like one returning your gate's interface, and a `global using
  static` naming one of your gate's types means no file is cleared just for
  the names it spells.

- **C#:** a project that compiles a file from another project's folder
  (`<Compile Include="..\Other\Stub.cs" Link="Stub.cs" />`) no longer makes
  every gate in the repository count as published. The file now counts as
  compiled by both projects. A link the tool cannot resolve, through a
  property or a wildcard, still makes every project count as reachable.

- **C#:** a target-typed `new(…)` is read by the type its context declares.
  A property `Dictionary<string, string> Txt { get; } = new(comparer)` no
  longer counts as a possible construction of a test fake built through its
  constructor's `bool`, and a test helper `Svc Make() => new(_fake)` hands the
  fake to the code under test rather than letting it escape.

- **C#:** a private test helper whose `bool` parameter builds a test fake
  (`private static Policy Make(bool enabled = true) => new(new
  StubGate(enabled));`) is resolved like one whose parameter chooses a stub:
  each test calling it with the value being removed is deleted, the others
  lose the argument, the parameter goes, and the fake is built with the kept
  value. A helper passing its own `bool` parameter on to such a helper
  (`Make(bool enabled = true) => Build(enabled)`) is resolved the same way, by
  its own calls. A call passing the kept value no longer has to be in a plain
  test: one in a `[Theory]` just loses the argument.

- **C#:** a test fake whose member is a get-only auto-property set from its
  primary constructor (`class FixedGate(bool on) : IGate { public bool
  IsEnabled { get; } = on; }`) is now handled like one returning `=> on`. A
  target-typed `new(…)` that cannot build a fake (it passes the wrong number
  of arguments, or sits outside the type a private fake is nested in) no
  longer keeps the gate.

- **C#:** an xUnit `[Theory]` that passes its own `bool` parameter to a test
  helper choosing the flag's stubbed value (`[InlineData(true, "new")]
  [InlineData(false, "old")] … Make(on)`) no longer keeps the gate. The rows
  for the value being removed are deleted, that column and the parameter go
  from the rest, and a theory with no row left is deleted. The pull request
  lists each one.

- **C#:** a test fake that serves several gates with one member
  (`class OnGate : ICheckoutGate, IWebhooksGate { public bool IsEnabled =>
  true; }`) no longer blocks removing each gate. When the member already
  returns the value the flag keeps serving, it is left as it is for the other
  gates, and the pull request lists it.

- **C#:** a class that takes your gate's interface through a constructor
  (`public Job(IGate gate)`, the usual dependency-injection shape) no longer
  stops every file that names the class from being cleared. Those files used
  to need a proof for each unrelated `IsEnabled` they read, such as one on an
  Entity Framework row, and when the proof failed the gate was left
  unremoved.

- **TSX and JavaScript:** a comment inside a folded `{...}` in JSX, as in
  `{/* why */ flag && <Panel />}`, is no longer dropped with the braces. Such
  a container is now left as it is.

- **C#:** a test that set a fake's knob to the value being removed and then
  handed the fake to code that sets it back (a helper method, a lambda) was
  deleted as a test of the removed branch, though it ran the kept one. When
  any test code in your repository writes the fake's knob outside a test
  body, a test is now decided by such a write or construction only if the
  fake stays within the test (written there, read, or passed to an object
  being constructed); otherwise the test and the wrapper are left for you.

## 1.16.0

### New

- **TypeScript and JavaScript:** a test about the branch being removed is now
  deleted even when it never sets the flag, as long as your flag registry
  declares that branch as the flag's default
  (`'my-flag': { default: false }`) and the test's title names the flag by a
  word of its key (`hides the GitHub link when the GitHub flag is off` for
  `web-social-login-github`). Such tests used to survive the removal and fail,
  since the code they asserted against was gone. Whenever the default was the
  removed branch, the pull request now also warns that tests leaving the flag
  unset run the kept branch from now on, and asks you to run the suite before
  merging.
- **TypeScript and JavaScript:** a removed constructor parameter now leaves
  its lists on one line too. When the removal deletes a constructor parameter
  the flag left unread, together with the argument each caller passed for it,
  and either list was written one element per line with one element left,
  `constructor(\n  private readonly log: Logger,\n) {}` comes out as
  `constructor(private readonly log: Logger) {}` and
  `new ReportService(\n  logger,\n)` as `new ReportService(logger)`. The
  conditions are the ones the helper parameters and their arguments already
  follow: two or more elements before the run, no comment inside the
  brackets, and a joined line that fits your Prettier `printWidth`, your
  `.editorconfig` `max_line_length`, or, with neither, the file's longest
  line.

## 1.15.0

### New

- **Dart:** a plain `import 'package:featureflip/featureflip.dart';` that a
  removal leaves unused is now removed, so `dart analyze` no longer fails on
  `unused_import`. Before, it was always kept, and a private field whose type
  was its last use (`final FeatureflipClient _client;`) was kept with it and
  named in the pull request. Now both go. What the Featureflip Dart SDK
  exports was read from every published version of the `featureflip`
  package, and none of them declares an extension, so nothing can rely on
  the import without naming something it exports. This applies only when the
  package's `pubspec.lock` resolves `featureflip` to one of those versions
  from pub.dev, and nothing overrides it. Without a lock, with a path, git or
  other-server source, or on a newer release, the import and the field stay
  as before.
- **TypeScript and JavaScript:** `@featureflip/edge`, the Cloudflare Workers
  SDK, is treated like the other Featureflip JavaScript SDKs. It does nothing
  when it loads, so an import of it that a removal leaves unused is deleted
  instead of being kept as a bare `import "@featureflip/edge";`.
- **TypeScript and JavaScript:** a test that stays because it tests the
  branch being kept no longer keeps a title describing a flag that is gone.
  When the title names the flag by its key in the kept state
  (`renders the summary when the my-flag flag is on and the cart has items`),
  the flag's condition is dropped from it
  (`renders the summary when the cart has items`). Only a fixed set of title
  shapes is rewritten, and only in files the run changed; any other title is
  reported as before. The pull request lists each rewrite, old title and new.
- **Every language:** the pull request now lists comments next to the code it
  changed that describe a flag's state without naming the flag, such as
  `// Skips polling while the flag is off.` above the line the fold
  rewrote. Before, only comments naming the key were reported. This is a guess
  from the wording ("the flag is on", "flag is disabled", "while the flag",
  "when the flag"), so these comments are listed and never edited.
- **TypeScript and JavaScript:** a parameter or argument list written one
  element per line is put back on one line when the removal leaves it with a
  single element. `function renderChecklist(\n  steps: number\n) {` now
  comes out as `function renderChecklist(steps: number) {`, so you no longer
  join it by hand in review. It applies to the helper parameters, their
  arguments, and the default-valued arguments this tool removes. A list is
  joined only when it had two or more elements before the run, holds no
  comment, and the joined line fits your Prettier `printWidth`, your
  `.editorconfig` `max_line_length`, or, with neither, the file's longest
  line. See README's known gaps for the details.
- **Every language:** a reported comment that describes the branch this pull
  request deleted ("the flag is off" when the flag serves `true`) is listed
  first, under its own heading, because it is now false rather than just out
  of date. That covers kept comments that name the flag too. A comment that
  hedges ("even when the flag is off") is not counted as one.
- **Ruby and ERB:** a keyless wrapper that is a Rails helper is now inlined
  where your views call it (`<% if new_checkout? %>`, `<%= new_checkout? %>`),
  and deleted once nothing else names it. It must be an instance method of a
  module in `app/helpers/` of a Rails application, named as Rails derives it
  from its file, and the template must be under that application's
  `app/views/`. Calls inside a block, a bare name without `?`, `!` or
  parentheses, and a statement tag whose value nothing uses are left alone and
  reported. Nothing in the repository may spell `include_all_helpers`,
  `clear_helpers` or `helpers_path`. Any other template naming a wrapper keeps
  it, as before (`other-language`). See README, "Wrapping the SDK".
- **Dart:** a private field set by a constructor is now removed when a caller
  passes it a variable or a Flutter widget's field. Before, that kept the
  field and its parameter and named them in the pull request. Two shapes are
  covered. The first is a variable declared in the caller's own file, either
  top-level or a `static` field of the enclosing class, whose initializer
  only builds a value (`final client = FeatureClient();` passed as
  `Svc(client)`). The same goes for a field built from one
  (`final _flags = Flags(client);`). Dart initializes such a variable when
  it is first read, and that initializer does nothing else. The second is
  `widget.client` inside a `State<CheckoutPage>` subclass, when `client` is
  a plain public field of the one `CheckoutPage` in the repository, typed
  with a class of the repository or of the Featureflip Dart SDK, and nothing
  in the repository declares a `client` or `widget` getter or a
  `noSuchMethod`, subclasses the state, or subclasses, implements or mocks
  the widget. Any other property
  (`this.widget.client`, `widget?.client`, `config.client`) is still kept,
  and so are a `State` with a `with` clause and a file that imports another
  package without a prefix or a `show` list: what it brings cannot be read,
  and a top-level `widget` it declared would be the one `widget.client`
  reads. See README, "Supported Dart/Flutter flag-read shapes".

### Fixed

- **Ruby:** a wrapper call whose argument is a name an earlier, already closed
  block bound (`items.each { |u| … }` then `Flags.on?(u)`) is no longer
  inlined. That name is a method call there, which inlining would drop
  (`argument-has-call`).
- **Dart:** a flag value held in a local and read in a string as `'$enabled\$'`
  (a template followed by an escaped dollar sign) is now inlined, giving
  `'${true}\$'`. The escape used to be read as part of the name, so that read
  was left behind and the whole flag was refused with "a string template still
  reads a variable the rewrite deleted".

## 1.14.0

### New

- **TypeScript and JavaScript:** a stranded import is no longer left behind as
  a bare `import "./m";` when the file's other imports already load everything
  in that module's graph that does work. A barrel that loads a store or a
  client the same file reaches anyway is the usual case. Only imports the
  compiler keeps count, and other files' imports never do. See README's
  caveats for the rules and the one ordering change it can make.
- **TypeScript and JavaScript:** a `paths` alias is now followed through a
  solution `tsconfig.json` (`references` plus `"files": []`, as in Vite's
  template) when the referenced configs that may compile the file agree. A
  stranded import of an inert module behind such an alias used to keep its
  bare import.
- **TypeScript and JavaScript:** an override left as `{}` is now dropped from
  the call it was passed to when it was the last argument and the function,
  declared at the top level of the same file and not generic, defaults that
  parameter to `{}`. `createWrapper(['/login'], {})` becomes
  `createWrapper(['/login'])`. The pull request lists each call it shortened.

### Fixed

- **TypeScript and JavaScript:** an override whose flag entry sat on a line of
  its own, leaving `{` and `}` on separate lines, was left empty without being
  listed in the pull request. It is now listed, or dropped as above.

## 1.13.0

### New

- **Every language:** a comment that names only the removed flag (or, in C#,
  only a type the run deleted) is removed, so the pull request no longer
  leaves `// Gated by the new-checkout flag.` behind for you to delete. A
  comment that also says anything else is kept and listed line by line, and
  the run's log reports it as a note rather than as a file that "still
  references" the flag. Licence headers, `TODO`s naming other work, doc
  comments as a whole, and text inside strings are never touched. See
  README's caveats for how "only" is decided.
- **Dart:** more unread private fields are deleted instead of being named in
  the pull request:
  - a field built by a constructor that only builds the object, a
    `FeatureClient();` or `FeatureClient() {}` with no initializer list in a
    class with no `extends` or `with` clause and no field initializer that
    may do work. That includes a keyless wrapper class
    (`final _flags = Flags();`) once its wrappers are deleted. Before, only a
    `const` constructor counted;
  - a field set by a constructor whose callers build the argument that way
    (`Svc(FeatureClient())`): the argument goes with the parameter;
  - a field that was the last use of an import: one of a library in the
    repository goes when nothing else it brings is used, and one of another
    package goes too when it has no prefix and one `show` list whose every
    name goes with the field
    (`import 'package:featureflip/featureflip.dart' show FeatureflipClient;`).
    A plain import of another package still keeps the field, since what it
    brings, extensions included, cannot be read.
- **Ruby:** a keyless wrapper is inlined at its callers and deleted once none
  is left, as in the other languages. It is a method of a class or module (an
  instance method, a `def self.` class method or a module function) whose
  whole body is one read of the flag
  (`def new_checkout? = @client.bool_variation("old-checkout", {}, false)`).
  A call is inlined only where its file proves it reaches that method: bare
  or through `self` inside the class's own methods, or through the class's
  name for a class method, with its value used and its arguments plain
  values. Because Ruby can define and call a method by name, a symbol or a
  string spelling the method anywhere keeps it, as do a test double, a class
  reopened in another file, `method_missing`, `prepend` and methods defined
  from computed names. A gem's instance methods are not inlined, and its
  public class methods are kept. Calls from ERB templates are not inlined
  yet; one keeps the wrapper. See README's "Wrapping the SDK".
- **Ruby:** Capistrano `.cap` tasks, Sorbet `.rbi` files and RBS `.rbs`
  signatures now count as Ruby files that can name a key constant or a
  wrapper, so a mention there keeps it.
- **Swift:** a keyless wrapper is inlined at its callers and deleted once none
  is left, as in the other languages. It is a function, or a method or
  computed property of a struct, enum or class, declared to return `Bool`,
  whose whole body is one read of the flag
  (`var newCheckout: Bool { client.boolVariation("old-checkout", default: false) }`).
  A call is inlined only where its file proves it reaches that declaration,
  in the wrapper's own module: a bare call of a function, the type's name or
  `Self` for a static member, and `self`, or a parameter, local or property
  written with the type as its type, for an instance member. A type with an
  inheritance clause, a subclassed or `open` class, and a member that is
  `open`, `class`, `override`, `dynamic` or has an attribute keep their
  wrappers, as do a key path, a `#selector` and a string naming the member. A
  `public` wrapper is kept unless its `Package.swift` declares no library
  product. See README's
  "Wrapping the SDK" for what is left alone, and why.

### Fixed

- **Dart:** a keyless wrapper called for nothing but its value, as the only
  statement of a braceless body (`if (c) flags.legacyCheckout;`, an `else`, a
  `for`, `while` or `do` loop), behind a label, or as the only statement of a
  `case`, is no longer deleted. Deleting it handed the body to the next
  statement, which then ran under the condition. The call is now kept and
  named in the pull request, and so is the wrapper.
- **Dart:** a private field whose type was named only in an import's `show`
  list is no longer deleted on the strength of that entry, which left the
  import unused (`unused_import`) when it came from another package.

## 1.12.0

### New

- **PHP:** a keyless wrapper is inlined at its callers and deleted once none
  is left, as in the other languages. It is a function, or a method of a
  class, declared to return `bool` (or with no return type), whose whole body
  is one read of the flag
  (`return $this->client->boolVariation('old-checkout', [], false);`). A call
  is inlined only where its file proves it reaches that declaration: a
  function name the file's namespace or a `use function` import resolves to
  it, the class's name or `self::` for a static method, and `$this`, a
  parameter typed as the class, or a `private` property typed as the class
  for an instance method. A class that is extended, abstract, has a parent,
  an interface, a trait or `__call`, or has a test double keeps its wrappers,
  as does a string naming the wrapper (a callable). A public wrapper of a
  Composer package that is not a `project` is kept. See README's "Wrapping
  the SDK" for what is left alone, and why.
- **Dart:** a private field left unread that a constructor sets is now
  deleted too, with what sets it: a `this._client` parameter, or an
  initializer-list entry (`: _client = client`) and the parameter it read
  when nothing else uses it. Every call of that constructor in the repository
  loses its argument, positional or named, through `new`, `const`, an import
  prefix, a redirecting `this(…)` or a subclass's `super(…)`. It happens only
  when every use of the class is accounted for: a private class in its own
  file, a public one in every Dart file of a package that is not published.
  A field whose initializer calls a `const` constructor with constant
  arguments (`final _client = FeatureClient();`) is deleted too. See README's
  Dart section for what is still kept and named in the pull request.

### Fixed

- **C#:** more gate families are removed whole instead of being kept by a
  proof that was too coarse:
  - a lookup over a local `Dictionary<K, Type>` of `typeof(…)` values no
    longer counts every string just because a file that does not parse uses
    a `Dictionary`; such a file may declare a type only under a name written
    right after `class`, `struct`, `interface`, `enum` or `record`;
  - in a file that compares names ignoring case, a string passed straight
    into another file's method (`Assert.True(Allowlist.IsAllowed(Kind.X,
    "IsEnabled"))`) no longer counts as naming the member;
  - a member lookup only tested for an attribute no longer keeps a gate
    whose wrapper file the run itself rewrote;
  - a constructor taking the gate interface is no longer kept by a
    target-typed `new(…)` whose type its context names
    (`static Resp Make() => new(…)`, `Resp r = new(…)`, an element of
    `new List<Resp> { new(…) }`) or that sits in a project that cannot see
    the class;
  - nor by `typeof` passed to your own attribute that keeps the `Type` in a
    get-only property only compared with `==` or `!=` (a test-coverage
    marker such as `[Covers(typeof(Job), …)]`).

## 1.11.0

### New

- **Python:** a function, method or `@property` whose whole body is one read
  of the flag (`return client.variation("new-checkout", ctx, False)`) is now
  inlined at every call its file proves is bound to it, and deleted once
  nothing names it. A function is proven when it is called bare in its own
  module, or through a top-level `from <its module> import name` or
  `import <its module> as m`; a method through `self` or `cls` inside its own
  class, or a static or class method through the class. The import of a
  deleted function is rewritten so the module still loads. A wrapper with a
  test double (`patch("app.flags.new_checkout")`, `MagicMock(new_checkout=...)`,
  `m.new_checkout.return_value = ...`) is left alone, and so is one exported
  through `__all__`, though its callers are still inlined. Set
  `inline-wrappers: false` to keep the old behaviour.
- **Dart:** a keyless wrapper is inlined at its callers and deleted once none
  is left, as in the other languages. It is a
  top-level function or getter, or a method or getter of a class, declared to
  return `bool`, whose whole body is one read of the flag
  (`bool get newCheckout => client.boolVariation('old-checkout', defaultValue: false);`).
  A call is inlined only where its file proves it reaches that declaration: a
  bare or prefixed call through an import of your package, the class's name
  for a static member, or a receiver every declaration of which in the file
  is written with the class as its type. A public wrapper of a package that
  may be published is kept. See README's "Wrapping the SDK" for what is left
  alone, and why.
- **Dart:** a private field whose every read was a flag read the run removed
  is deleted too, since `dart analyze` reports it as `unused_field` and exits
  non-zero. It goes when nothing else in its library sets it and its
  initializer cannot do work: absent, constant, or never run because the field
  is `late` or `static`. One that a constructor sets (`this._client` or an
  initializer list), one whose initializer may do work, one whose deletion
  would leave an import or a private declaration unused, an annotated field
  and a field of a library with `part` files are kept and named in the pull
  request instead.

### Behaviour changes

- **C#:** a gate method that builds its evaluation context before it reads
  the flag (`var ctx = new EvaluationContext { … }; if (orgId is { } o)
  ctx.Set(…); return _client.BoolVariation(…, ctx, false);`) is now inlined
  at its callers and removed like a one-line gate. Those statements may only
  build values that end up in the read's arguments.
- **C#:** a test fake set by a knob no longer has to default to the value the
  flag keeps serving, and may be a `private` class nested in a test class. A
  test that sets it to the removed value through a host's field
  (`factory.Gate.Enabled = false;`) is resolved like any other write, a test
  that hands it, never set, straight to what it builds is decided by its
  default, and a test that
  switches it to the removed value part-way through loses only the
  statements run that way. The pull request lists each such part.
- **C#:** once a gate family is complete, the run also removes a test host's
  field holding a fake (with the registration of it as the instance), a call
  of a test host's own registration helper, a middleware that only consulted
  the gate and now passes every request on (with its `UseMiddleware<…>()`
  registration and its tests), a test class the run's test edits left empty,
  and a comment standing alone above a deleted registration that names the
  flag or a deleted type.
- **C#:** a fallback's setting in a shared options class is removed even when
  tests build the options class into `new ConfigGate(Options.Create(new
  FeaturesOptions { … }))`, and when callers pass a configuration they build
  themselves or a top-level program's `builder.Configuration`.
- **C#:** a string such as `"*"` no longer keeps a gate as a possible prefix
  lookup unless your C# spells a lookup that takes a prefix (`GetMember`,
  `GetMembers`, `FindMembers`, `Type.FilterName`). Another language's source
  outside every C# project, such as a script's fixture, now counts as prose
  when it names a gate's type.

### Fixed

- A removal that deletes a whole file no longer fails the run after its
  branch is pushed. Switching the checkout back to your base branch was
  refused because the deleted files were back on disk but no longer tracked,
  which in `mode: remove` stopped every later flag in that run and in
  `mode: pr-command` reported a re-run that had updated the pull request as
  failed.

## 1.10.0

### Behaviour changes

- **TypeScript and JavaScript:** when a loop like `for (var i = 0; <flag>; i++)`
  is removed, the `var i = 0;` kept in its place is removed too if nothing
  else reads `i`. It used to be left behind.
- **TypeScript and JavaScript:** in a file that holds JSX, a named import the
  fold left unused is kept when another name in the same braces stays
  (`import { h, other } from "preact"`). With the classic JSX runtime every
  element calls its factory, such as Preact's `h`, without spelling it, so
  removing it broke the elements left behind. In a file that calls `eval`, no
  import is removed, since `eval` can read any of them by a string.
- **TypeScript and JavaScript:** in a file that holds JSX, the import of the
  JSX factory is kept even when it is the only name in its statement, such
  as `import React from "react"` or `import { h } from "preact"`. The factory
  is the `jsxFactory` or `jsxFragmentFactory` your `tsconfig.json` or
  `jsconfig.json` sets, or else `React` (and `h` and `Fragment` in a file that
  imports from `preact`), along with any name a `@jsx` or `@jsxFrag` comment
  gives. It used to be removed once the cleanup took out its last written
  use, which broke every JSX element left in the file.

## 1.9.0

### Behaviour changes

- **Java:** a local holding a literal that the fold left unread is removed
  inside a lambda, an anonymous class or a `static` initializer too. It used to
  be left there.
- **Kotlin:** a local holding a literal that the fold left unread is removed
  inside a lambda, an anonymous function, an object expression, an `init`
  block or a property accessor too. It used to be left there. A lambda's last
  statement still stays, since it is the lambda's value.
- **Kotlin:** an aliased import the fold left unused (`import a.b.C as D`) is
  removed when the file spells neither `D` nor `C`. It used to be kept in every
  case.
- **Java and Kotlin:** removing an import that sat alone between two blank
  lines also removes one of them, so the file is not left with two blank lines
  in a row.

## 1.8.0

### Behaviour changes

- **Python:** a local the fold left unread is kept, not deleted, when deleting
  it could change or break the function. That covers a function that spells any
  non-ASCII name (Python reads `ｒetries` as `retries`), a dunder such as
  `__class__`, a `~` on a number (`~1.5` raises), a container inside a set or
  used as a dict key (`{[1]}` raises), and a first statement followed by a
  parenthesised string (`("doc")` would become the docstring).
- **C#, Dart, Go, Java, JavaScript, Kotlin, PHP, Ruby, Swift and TypeScript:**
  a comment at the end of a removed statement's line is removed with it. It
  used to be left at the end of the line above (`{ // remove after rollout`)
  or after the member that stays, where it read as a note about kept code.
- **C#, Dart, Go, Java, JavaScript, Kotlin, PHP, Ruby, Swift and TypeScript:**
  code that followed a removed statement on its line keeps a line of its own.
  It used to be joined onto the line above, and could end up inside a comment
  there. In Kotlin and Swift, a removed statement followed on its line by a
  block comment and more code (`dead(); /* note */ next()`) is refused
  instead, because the line left behind does not parse.
- **Python:** removing the last `elif`, `else`, `except` or `finally` clause
  keeps the blank lines after it, so the two blank lines before the next
  top-level function stay. The same holds for a `finally` on its own line
  after a `catch` in TypeScript and JavaScript.
- **Python:** a literal local the fold left unread is removed even when a
  comment on its line mentions its name (`retries = 3  # retries left`).
- **Ruby:** more locals the fold left unread are removed: one written in a
  block inside a method, an only `x ||= <literal>` or `x &&= <literal>`, and a
  method's or block's last `x = value`, which becomes `value`, so what it
  returns is unchanged. Removing a last `elsif` or `else` also removes a blank
  line directly above it, which would have sat just before `end`.
- **Ruby:** a local is kept when deleting it could change or break the method:
  a `~` on anything but an integer (`~1.5` raises), a range whose ends do not
  compare (`1..'a'` raises), a range end under `!`, `not` or `defined?`
  (`!1..2` raises), and a local
  next to a range left open at the end of a line (`x = 1..`), which Ruby
  continues onto the next line.
- **PHP:** a local is kept when its function names `assert`,
  `mb_ereg_replace` or `mb_eregi_replace`, which on PHP 7 can run a string
  that reads it as code. An `Assert::` class counts too.

## 1.7.0

### Removes more

- **C#:** what a complete keyless wrapper with an interface leaves behind is
  removed too: the emptied interface and classes (and their files), their
  dependency-injection registrations, the constructor parameters, fields and
  arguments that passed the interface around, the test mocks and tests that
  only built them, the options class (or setting) an inert implementation read
  with its binding and `appsettings*.json` key, and the `using`s of a namespace
  this empties. Anything that cannot be proven keeps all of it, and the pull
  request says why; the flag is removed either way.
- **Go:** a label whose last `break`, `continue` or `goto` the fold removed is
  removed too. Go rejects an unused label, so the pull request did not build.
- **TypeScript and JavaScript:** an unread `private` or `#` field is removed,
  not just named in the pull request, when deleting it skips no work. The
  constructor parameter that fed it, and every caller's argument, go too when
  that can be proved.
- **TypeScript and JavaScript:** an unread constructor parameter is removed
  through a subclass that has no constructor of its own. When the removal
  leaves a subclass's plain constructor parameter unused
  (`constructor(c, l) { super(c, l); }`), that parameter and every caller's
  argument are removed too. A case that cannot be proved is named in the pull
  request, for `noUnusedParameters`.
- **C#:** removing an unread primary-constructor parameter now continues down
  a forwarding chain (`class Passing(IClient c, ILog l) : Svc(c, l)`), so no
  CS9113 is left behind. Callers that pass named arguments
  (`new Svc(client: c, log: l)`, `: base(…)`, `: this(…)`) no longer block the
  removal.
- **JavaScript:** a keyless wrapper with its own hand-written `.d.ts` is
  deleted together with its declarations, instead of being kept.
- **Java and Kotlin:** a keyless wrapper behind a public interface is inlined
  when its Gradle or Maven module provably publishes nothing. Anything the
  Action does not recognise counts as published, and the interface stays.
- **TypeScript:** a jest-mock-extended or ts-mockito class mock declared again
  in every test (`const m = mock<Flags>()`) no longer keeps its wrapper from
  being removed. The `let m; beforeEach(…)` shape still does.
- **TypeScript and JavaScript:** a stranded import of a Featureflip SDK
  (`@featureflip/js`, `/node`, `/browser`, `/react`, `/react/testing`) is
  deleted, instead of being left as a bare `import '@featureflip/react';`.
  This includes a `tsconfig.json` or `jsconfig.json` that extends a base config
  by relative path, which the Action reads the way the compiler does. The
  import is kept when the compiler could read the name as a file in your
  repository, or when a config cannot be read for certain. That covers a
  package `extends` such as a `@tsconfig/*` preset, a `baseUrl` that starts
  with `${configDir}` or is `null`, `paths` set to `null`, `moduleSuffixes`, a
  repeated key, and a file such as `@featureflip/react.ts` in the importing
  file's directory or one above it.
- **TypeScript and JavaScript:** a stranded CommonJS `require` of a module that
  does nothing on load is deleted (`import x = require(…)`,
  `const client = require(…)` and the destructured form), instead of being
  left as `require("./m");`.
- **TypeScript and JavaScript:** a `do { … } while (false)` left by a fold is
  unwrapped, and an emptied `static {}` block is deleted.
- **Kotlin:** dead `when` arms that share a line with another arm
  (`a -> 1; false -> 2`) fold. They were refused before.
- **C#:** a key constant read through its type from the same file
  (`Flags.NewCheckout` beside `public static class Flags`) is folded and its
  declaration removed. The run used to report no changes.
- **C#:** an interpolated string with an escaped brace right before a hole
  (`$"{{{Flags.On("k")}}}"`) is now analysed, so a flag read inside the hole
  folds. The file used to be refused. A key constant read only inside such a
  hole is now seen, so its declaration is kept.
- **Java:** the statement after a `try` whose body the fold left always
  exiting is removed and listed, unless a `catch` block can fall through, and
  so is a statement after a folded `yield`. Both are `unreachable statement`
  errors, and the pull request did not build.
- **Go:** two names declared together and both left unused by the fold
  (`x, y := 3, load()`, `var low, high = 1, 9`) are removed, the value kept as
  `_ = load()` when it may have a side effect. So is a local whose name a
  function literal's parameter, a same-named local in another block or a
  struct literal key also spells. These flags used to be refused.
- **Kotlin and Dart:** a short string template that reads an inlined local
  (`"$ok yes"`, `'$enabled'`) is rewritten as the braced literal,
  `"${true} yes"`. The flag used to be refused.
- **PHP:** an `if` without braces folds (`if (!<read>) return 1;`), and so does
  a `match`: an arm of `match (true)` with the read as its condition, a
  `match` left with only its `default`, and a `match` on the read itself.
  These used to be refused.
- **Dart:** a collection-`for` whose element is a collection-`if` on the read
  folds. Served false, the whole `for` goes when it loops over a `List` or
  `Set` parameter inside a literal whose element type is written out;
  anywhere else the flag is still refused.

### Refuses instead of rewriting

Each of these used to be rewritten in a way that could change what the code
does. The run now exits 1 and names the file. Fix it by hand, or add the key
to `ignore`.

- **Java and C#:** a pattern guard served true (`case String s when <read>`)
  ahead of any later case but `default` / `_`, once a later case with the very
  same pattern has been deleted (it could never run). Both compilers read
  `when true` as no guard, so a later case the pattern covers no longer
  compiled. In Java, a colon-form `case … when <read>:` is refused on both
  values, since `javac` rejects a constant guard there.
- **Go:** a local bound to the read is refused when the function reads an
  outer variable of the same name above the local's declaration. The inlining
  rewrote that read too. When the function spells the name for anything else
  (a `range` variable, an `if` initializer, a function literal's parameter, a
  later `:=`, an assignment, a struct literal key or `&name`), the local is not
  inlined and `name := true` stays with its reads. The inlining used to rewrite
  those too: most results did not build, and a `range` variable became
  `for _, true := range …`, which builds and runs the loop differently.
- **Go:** a flag whose removal leaves a local declared and no longer used,
  when neither cleanup can remove it: two names declared together when one is
  still read, three or more names, a `:=` that also redeclares a name, several
  names on one spec in a `var ( … )` group, or a local whose name is also a
  struct literal key of a type not declared in the file. The pull request used
  to open anyway, and Go rejected it with `declared and not used`. The output
  names the local and its function.
- **PHP:** a dangling `else` (`if ($a) if (<read>) { … } else { … }`, also
  behind a brace-less `foreach`, `for` or `while`). PHP gives the `else` to the
  inner `if`, and the fold used to hand it to the outer one, on both values.
- **PHP:** a `match` on the read whose arm lists a call before the literal
  (`audit(), true => …`). The fold used to pick the arm and drop the call.
- **TypeScript and JavaScript:** a dead branch that declares a `var`. The name
  is hoisted and may be read after the `if`, so the branch is kept, and the
  `if` left testing a literal is refused. Deleting the branch used to drop the
  declaration.
- **Kotlin:** an `if` used as an expression whose surviving branch holds more
  than one statement. Splicing it flat made the branch's first statement the
  value.
- **C# and TypeScript constructor-parameter removal** is refused when the
  class is also constructed in a way the Action cannot follow: a C# attribute
  (`[Foo(…)]`), an XML-doc `cref`, `Activator.CreateInstance` with the type
  named in a string, or a TypeScript computed construction
  (`new m['Svc'](…)`, `Reflect.construct`).
- **C#** constructor-parameter removal is refused when the class has another
  explicit constructor with parameters (which used to produce a duplicate
  constructor, CS0111), and for a `partial` derived type.
- **TypeScript and JavaScript** constructor-parameter removal is refused when
  an `.html` page mentions the class, because a `<script>` there may call it.
- **TypeScript and JavaScript:** a `do { … } while (false)` that cannot be
  unwrapped safely is refused. A comment outside its braces used to be dropped.
- **Ruby:** an `if` or `unless` used as a value folds only when the branch it
  keeps is one simple expression. Several statements, a call whose arguments
  have no parentheses, and a dead branch in an argument are refused. So is a
  subject-less `case` in the same position, a `when a, b`, and the only `when`
  of a `case` that keeps an `else`. `x = if <read>; a; b end` used to become
  `x = a` followed by a loose `b`.

### Behaviour changes

- **Every language but TypeScript, JavaScript and Python:** a call to the left
  of the read is kept. `track() || <read>` served true and `track() && <read>`
  served false used to fold to the bare literal, dropping the call and what it
  did; they now come out as `track() || true` and `track()`.
- **TypeScript and JavaScript:** a conditional callee folded to one side keeps
  the `this` the call had. `(<read> ? obj.m : other)()` becomes `(0, obj.m)()`
  or `other()`, never `obj.m()` (which binds `obj`) or `(other)()` (which
  TypeScript's CommonJS output binds to the module object).
- **Every language:** blank lines inside a multi-line string literal (a
  template literal, a raw or verbatim string, a text block, a heredoc) are left
  alone. Every rewritten file used to have them collapsed, changing the value.
- **Go:** a read bound beside another name (`a, on := load(), <read>`) keeps the
  other binding, `a := load()`. Both names used to be deleted, taking the call
  with them. What follows a folded `break`, `continue` or `goto`, a `return` in
  a `case` or `select` clause, or a `switch` whose clauses all return, is
  deleted, so `go vet` reports no unreachable code. A comment after the `}` the
  fold removes trails the spliced body instead of landing on a line of its own.
- **Ruby:** a local written more than once, read past the branch or block that
  writes it, or an instance variable keeps its declaration as `x = true`.
  Inlining it used to leave `nil`, a `NameError` or `true ||= x`. A write used
  as a value (`if (x = <read>)`, `x = <read> or y`) is replaced by its value
  rather than deleted, and a dead modifier `x if <read>` that was a method's
  last statement becomes `nil`, keeping what the method returns.
- **Ruby:** a local that nothing in its method reads is also cleaned up when
  the removed branch spelled its name as a method or a hash key (`retries = 3`
  beside a dead `g(retries: 1)` or `obj.retries`): a literal is deleted and a
  call kept as a statement, as for a local the fold stranded. It was already
  unused, and RuboCop flags it; the pull request names it with the rest.
- **Swift:** a `var` bound to the read that is later assigned, has a method
  called on it (`x.toggle()`) or is passed `inout` keeps its declaration.
  Inlining it used to write `true = …` or `true.toggle()`.
- **C#:** a local passed as an `out` or `ref` argument, or written by a
  deconstruction, keeps its declaration (`out true` did not compile). A local
  function declared after a folded `return` is kept, since the code that runs
  may call it.
- **Java and C#:** a later `switch` case with the same pattern as a guard
  served true is deleted. It could never run, and the flag used to be refused.
- **Kotlin:** a private property read as `this.name` folds (`this.true` used
  to be written). A surviving branch that is an unbraced loop body keeps its
  braces.
- **Dart:** a redundant `x = true;` that is an unbraced `if` body becomes `{ }`.
  Deleting it handed the body slot to the next statement.
- **PHP:** where a logical operator folds away in a value position, the operand
  it keeps is cast (`return (bool) $x;`), since `&&`, `||`, `and` and `or`
  always yield a bool.
- **PHP:** a `match` folded inside a larger expression keeps its parentheses:
  `match (true) { <read> => $a + 1, default => 0 } * 3` becomes
  `($a + 1) * 3`, never `$a + 1 * 3`. A `goto` label after a folded `return`
  is kept.
- **Go:** a comment at the end of a removed local's line goes with the local.
  Left behind, it ended up on the function's signature line.
- **Kotlin, Java and Go:** a function with the same name and parameters as the
  one reading the flag, in another class of the same file, is left alone. The
  inlining used to rewrite it as well, which in Kotlin could write
  `val true = …`.
- **Kotlin and Dart:** a local is inlined only when every read of its name lies
  between its declaration and the end of its block. A Kotlin `private`
  property read bare inside a lambda, an extension, an object expression or a
  nested class, or shadowed by a constructor parameter, keeps its declaration.
- **TypeScript and JavaScript:** a comment between `else` and its unbraced
  statement no longer swallows that statement, and an arrow body that folds to
  an object literal is parenthesised (`=> ({ … })`) rather than becoming a
  block.
- **ERB:** a deleted tag written with trim markers takes the newline and
  indentation they trimmed, so a `.text.erb` template renders exactly as before.
- **Every language:** a flag key is matched only against a string literal's
  whole value. A literal that merely starts or ends with the key, because an
  interpolation or an escape splits it (Python `f"old-checkout{env}"`, PHP
  `"old-checkout$env"`, Swift `"old-checkout\(env)"`, `"old-checkout\x2dv2"`),
  reads a different flag, and that read used to be folded and its key constant
  deleted. It is now left alone.
- **Archive modes:** only a removal merged into the base branch counts. A
  removal pull request retargeted to another branch and merged there used to
  archive the flag although the base branch still read it. The base branch is
  `base-branch`, or the repository's default branch when that is unset, so a
  cleanup workflow that sets `base-branch` needs the same value in its
  `archive-sweep` and `archive-on-deploy` workflows.
- **`archive-on-merge`:** a pull request from a fork never archives anything,
  whatever its branch is called. Under `pull_request_target`, a fork branch
  named like a removal branch could archive any flag once merged.
- **Archive modes and `remove`:** a GitHub answer to a pull-request lookup that
  is not a list (a proxy's HTML page, an error object sent with status 200) now
  fails the run instead of reading as "no pull request". Before, the sweep
  could drop a merged removal from its backlog, and `remove` could treat a
  branch as having no pull request.
- **C#:** a stranded `private` method is kept when deleting it would leave a
  field that only it assigned (CS0649) or only it read (CS0169, CS0414), each
  an error under `TreatWarningsAsErrors`.
- **C#:** a key constant declared in another file is kept, and the pull
  request says why, when a file reflects over its class as a whole
  (`typeof(FeatureKeys).GetFields()`, `Type.GetType("Shop.Flags.FeatureKeys")`,
  a subclass or an alias of it). Before, the constant was deleted once every
  read that named it was folded, and the reflection silently lost it.
- **C#:** the same holds when the reflection is in a Razor view, a XAML file,
  or a VB, F# or other .NET file the Action does not rewrite
  (`typeof(FeatureKeys)`, `GetType(FeatureKeys)`, `typeof<FeatureKeys>`,
  `{x:Type local:FeatureKeys}`). Reading another constant there
  (`FeatureKeys.Other`) still lets the removed one go.
- **Dart:** a key constant declared in another file is kept when any file
  imports or exports `dart:mirrors`. A mirror reaches a constant without
  naming it (`reflectClass(FeatureKeys).declarations`, or every loaded library
  through `currentMirrorSystem()`), so the constant used to be deleted while
  still reachable. Mirrors exist only on the Dart VM, so Flutter and AOT
  packages are unaffected.
- **Java and Kotlin:** a key constant declared in another file is kept, and
  the pull request says why, when any Java, Kotlin, Groovy or Scala file takes
  its owner whole: a class literal (`RuntimeKeys.class.getFields()`,
  `RuntimeKeys::class.java`), `Class.forName("app.RuntimeKeys")`, the same for
  a subclass, or a Kotlin object handed on as a value. A class handed to a
  test double or a logger (`mock(CheckoutGate.class)`, Spock's
  `Mock(CheckoutGate)`, `mockk`, `getLogger`) or named in Spring's `@Import`
  or a Spring test double's annotation (`@MockBean`, `@MockkBean`) does not
  count. Before, the
  constant was deleted once every read that named it was folded.
- **PHP:** a key constant declared in another file is kept when a heredoc, a
  nowdoc, a `b'...'` string or a string spelling the class through escapes
  (`"App\\Flags\\\x4Beys"`) names its class. Those strings were not read
  before, so the constant was deleted while `constant()` or reflection could
  still reach it.
- **PHP:** a namespace-level key constant (`const NEW_CHECKOUT = '...';`) is
  kept when its name can be built at run time: `constant('App\\Flags\\' . $n)`,
  `constant(__NAMESPACE__ . '\\' . $n)` inside that namespace, or
  `get_defined_constants()`, which lists every user constant. These used to
  let it be deleted.
- **PHP:** a key constant declared in another file is kept, and the pull
  request names the line, when a Twig, Latte, Smarty, Volt or Blade template
  builds a constant's name from its class
  (`constant('App\\Flags\\Keys::' ~ name)`,
  `constant(\App\Flags\Keys::class . '::' . $name)`). Before, the constant
  was deleted and the template's lookup failed at run time. A template that
  reads another constant by its whole name (`constant('App\\Flags\\Keys::ALL')`)
  does not keep the key constant.
- **PHP:** a class key constant is also kept when an instance of its class
  is created (`new Keys()`), received through a typed parameter, property or
  return (`Keys $k`, which a container autowires), or handed on as `$this`
  from a subclass. An instance reaches every constant
  (`new \ReflectionObject($k)`, `get_class($k)`), and where it goes is not
  followed. A service that declares its own flag constants and is constructed
  or injected now keeps them.
- **Ruby:** a key constant is kept when another file holding Ruby reads it,
  not only a `.rb`, `.rake` or `.erb` file. That covers views (`.jbuilder`,
  `.jb`, `.haml`, `.slim`, …), project files (`Rakefile`, `Gemfile`,
  `config.ru`, a `.gemspec`, …) and `bin/` scripts with a Ruby shebang.
  `Gate::FLAG_KEY` in a HAML view used to let the constant be deleted. HAML and
  Slim are not parsed, so one keeps the constant whenever it names it or its
  owner.
- **Ruby:** a flag read in one of those files is now listed in the pull
  request among the files that still reference the flag. The Action does not
  rewrite them, and it used to say nothing about them, so the pull request
  looked like a complete removal.
- **PHP, Java, Kotlin, C#, Python, Ruby and Dart:** a key constant is kept,
  and the pull request names the line, when the file declaring it takes its
  owner whole: `(new \ReflectionClass(self::class))->getConstants()` inside
  the class, `Keys.class.getFields()` inside `Keys`, `typeof(FeatureKeys)`
  inside `FeatureKeys`, `constants` or `const_get` in a Ruby module, a Python
  module importing and handing on itself, or `dart:mirrors` imported there.
  Before, only another file counted, so the constant was deleted and the
  owner's own listing silently lost it. The file is left as it is.
- **C# and Java:** naming a class for a logger or an equality contract no
  longer keeps its key constants, in any file: `ILogger<Owner>`,
  `Log.ForContext<Owner>()`, `LogManager.GetLogger(typeof(Owner))`,
  `IEquatable<Owner>`, `IComparable<Owner>`, and
  `Logger.getLogger(Owner.class.getName())`. None of them reads a field.
- **Ruby:** a dead `if`, `unless`, `case` or `while` that was the last
  statement of a method or block becomes `nil`, so the method returns what it
  did before. A dead loop there is listed in the pull request.
- **Ruby:** a callback condition you wrote yourself (`if: -> { true }`) and an
  empty RSpec hook (`before(:each) { }`) are left alone. Only ones a flag
  removal produced are cleaned up.
- **Java and Dart:** every statement a fold left unreachable after a `return`
  is listed in the pull request. The first one used to be missing.
- **Dart:** a local the fold left unused that held a number, a string, a
  boolean, `null`, a list, set or map of those, or no value at all, goes with
  the comment at the end of its line. The comment used to be left behind on a
  line of its own.
- **Every language but Go and ERB:** a blank line a removal leaves just inside
  a class, method or block, after its opening line or before its closing `}`
  or `end`, is removed. RuboCop's `Layout/EmptyLinesAround*Body` cops used to
  flag it. A blank line that was already there is kept.
- **Every language:** a file with Windows (CRLF) line endings throughout keeps
  exactly one `\r\n` per line wherever the removal deletes or folds code.

### Output

- **Go:** a comment on a removed import's line goes with it, and so does the
  comment heading a section the import was alone in. Left behind, either one
  made `gofmt -l` list the file.
- A `//` comment that trailed a removed argument or parameter goes with it,
  instead of moving onto the item before. A tab between items stays a tab.
- The text a fold moves is re-indented to where it lands, and the blank line a
  removed `}` or `end` left behind is gone (Go, Ruby, Swift).
- Deleting a file's first statement takes the line break after it, so the file
  no longer starts with a blank line.
- **ERB:** a multi-line tag the removal rewrote comes back as one tag. Split in
  two, it rendered an extra newline.

### Integrations

- **CircleCI:** the `featureflip/flag-cleanup` orb is published. The README has
  a "Running it on CircleCI" section. The orb offers `remove` and
  `archive-sweep`.
