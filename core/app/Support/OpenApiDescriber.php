<?php

namespace App\Support;

use Illuminate\Foundation\Http\FormRequest;
use Illuminate\Http\Request;
use Illuminate\Http\Resources\Json\JsonResource;
use Illuminate\Routing\Route;
use Illuminate\Support\Facades\Validator;
use Illuminate\Validation\Rule;
use Illuminate\Validation\Rules\Enum;
use Illuminate\Validation\Rules\Password;
use PhpParser\Node;
use PhpParser\Node\Expr;
use PhpParser\Node\Stmt;
use PhpParser\NodeFinder;
use PhpParser\NodeTraverser;
use PhpParser\NodeVisitor\NameResolver;
use PhpParser\ParserFactory;
use ReflectionClass;
use ReflectionMethod;

/**
 * Reads a route's controller source to describe its operation in the OpenAPI contract: the fields its validation
 * accepts and the fields its API resource returns. Only literal rules and keys are read; anything computed at run
 * time is left out rather than guessed, so the contract never claims more than the code shows.
 */
final class OpenApiDescriber
{
    private const ALLOWED_FUNCTIONS = ['implode', 'array_keys', 'array_values', 'count', 'array_merge', 'strtoupper', 'strtolower', 'array_map'];

    /** How many calls away from the action its input is followed. */
    private const MAXIMUM_DEPTH = 5;

    /** Request methods that do not read what the client sent as fields. */
    private const NO_INPUT = ['user', 'ip', 'session', 'hasSession', 'route', 'header', 'bearerToken', 'userAgent', 'expectsJson'];

    /** @var array<string, array<Node>> parsed files, by path */
    private array $files = [];

    /**
     * The method being read: its body, the class it is written in, the class `$this` is, the variables that hold the request or its
     * input, whether a parameter is null in this call, and the class of its typed parameters.
     *
     * @var array{node: Node, lexical: string, concrete: string, requests: list<string>, inputs: list<string>, nulls: array<string, bool>, types: array<string, string>}|null
     */
    private ?array $scope = null;

    /** @var list<string> variables being resolved, so one that refers to itself ends */
    private array $resolving = [];

    private NodeFinder $finder;

    public function __construct()
    {
        $this->finder = new NodeFinder;
    }

    /**
     * The validation rules a route's action applies to its input, by field name, as lists of rule strings.
     *
     * @return array<string, list<string>>
     */
    public function rules(Route $route): array
    {
        $method = $this->actionMethod($route);
        if ($method === null) {
            return [];
        }
        $rules = [];
        foreach ($method['reflection']->getParameters() as $parameter) {
            $type = $parameter->getType();
            if ($type instanceof \ReflectionNamedType && ! $type->isBuiltin() && is_subclass_of($type->getName(), FormRequest::class)) {
                $rules += $this->rulesOfMethod($type->getName(), 'rules');
            }
        }

        return $rules + $this->methodRules($method['reflection'], $this->actionScope($method), 0);
    }

    /** Whether a route's action reads anything the client sends in the body; one that reads something unclear counts as reading it. */
    public function readsInput(Route $route): bool
    {
        $method = $this->actionMethod($route);
        if ($method === null) {
            return true;
        }
        foreach ($method['reflection']->getParameters() as $parameter) {
            $type = $parameter->getType();
            if ($type instanceof \ReflectionNamedType && ! $type->isBuiltin() && is_subclass_of($type->getName(), FormRequest::class)) {
                return true;
            }
        }

        return $this->scopeReadsInput($this->actionScope($method), 0);
    }

    /**
     * The fields of the API resource a route's action returns, with the schema each value shows, and whether the
     * response holds a list of them.
     *
     * @return array{properties: array<string, array<string, mixed>>, list: bool}|null
     */
    public function responseFields(Route $route): ?array
    {
        $method = $this->actionMethod($route);
        if ($method === null) {
            return null;
        }
        foreach ($this->finder->find($method['node'], fn (Node $node): bool => $node instanceof Expr\StaticCall || $node instanceof Expr\New_) as $call) {
            if (! $call instanceof Expr\StaticCall && ! $call instanceof Expr\New_) {
                continue;
            }
            $class = $call->class instanceof Node\Name ? $call->class->toString() : null;
            if ($class === null || ! is_subclass_of($class, JsonResource::class)) {
                continue;
            }
            $list = $call instanceof Expr\StaticCall && $call->name instanceof Node\Identifier && $call->name->toString() === 'collection';
            $fields = $this->resourceFields($class);
            if ($fields !== []) {
                return ['properties' => $fields, 'list' => $list];
            }
        }
        foreach ($this->finder->findInstanceOf($method['node'], Expr\MethodCall::class) as $call) {
            if (! $call->name instanceof Node\Identifier || $call->name->toString() !== 'json' || ! isset($call->args[0]) || ! $call->args[0]->value instanceof Expr\Array_) {
                continue;
            }
            foreach ($call->args[0]->value->items as $item) {
                if ($item?->key instanceof Node\Scalar\String_ && $item->key->value === 'data' && $item->value instanceof Expr\Array_) {
                    $fields = $this->arrayFields($item->value);
                    if ($fields !== []) {
                        return ['properties' => $fields, 'list' => false];
                    }
                }
            }
        }

        return null;
    }

    /** The first sentence of the action's doc comment, when it has one. */
    public function description(Route $route): ?string
    {
        $method = $this->actionMethod($route);
        $comment = $method === null ? false : $method['reflection']->getDocComment();
        if ($comment === false) {
            return null;
        }
        $text = trim((string) preg_replace(['#^/\*\*|\*/$#', '#^\s*\*\s?#m'], '', $comment));
        $text = trim((string) preg_replace('/\s+/', ' ', explode("\n\n", $text)[0]));
        $text = trim((string) preg_replace('/@\w+.*$/', '', $text));

        return $text === '' ? null : $text;
    }

    /**
     * Converts Laravel rules for one request into a JSON schema object; nested `a.b` and `a.*` keys become
     * properties and items.
     *
     * @param  array<string, list<string>>  $rules
     * @return array<string, mixed>
     */
    public function schemaFromRules(array $rules): array
    {
        $root = ['type' => 'object', 'properties' => []];
        foreach ($rules as $key => $list) {
            if (in_array('prohibited', $list, true)) {
                continue;
            }
            $segments = explode('.', $key);
            $node = &$root;
            foreach ($segments as $index => $segment) {
                $last = $index === count($segments) - 1;
                if ($segment === '*') {
                    $node['type'] = 'array';
                    $node['items'] ??= [];
                    $node = &$node['items'];
                } else {
                    if (($node['type'] ?? 'object') !== 'object') {
                        $node['type'] = 'object';
                    }
                    $node['properties'][$segment] ??= [];
                    if ($last && $this->isRequired($list)) {
                        $node['required'][] = $segment;
                    }
                    $node = &$node['properties'][$segment];
                }
                if ($last) {
                    $field = $this->fieldSchema($list);
                    if (isset($node['items']) || isset($node['properties'])) {
                        unset($field['type']);
                    }
                    if (in_array('nullable', $list, true)) {
                        $node['nullable'] = true;
                    }
                    $node = array_replace($node, $field);
                }
            }
            unset($node);
        }

        return $this->tidy($this->maps($root));
    }

    /**
     * Settles what only the whole tree shows: an object with free keys has its value schema collected as items, and a list or an
     * object described by its own fields may still be null.
     *
     * @param  array<string, mixed>  $node
     * @return array<string, mixed>
     */
    private function maps(array $node): array
    {
        foreach ($node['properties'] ?? [] as $name => $property) {
            $node['properties'][$name] = $this->maps($property);
        }
        if (isset($node['items'])) {
            $node['items'] = $this->maps($node['items']);
        }
        if (($node['map'] ?? false) === true) {
            $node = array_replace($node, ['type' => 'object', 'additionalProperties' => $node['items'] ?? true]);
            unset($node['map'], $node['items'], $node['minItems'], $node['maxItems']);
        }
        if (isset($node['nullable'])) {
            if (isset($node['type']) && ! in_array('null', (array) $node['type'], true)) {
                $node['type'] = [...(array) $node['type'], 'null'];
            }
            unset($node['nullable']);
        }
        // Only a list can hold repeats.
        if (isset($node['uniqueItems']) && isset($node['properties'])) {
            unset($node['uniqueItems']);
        }

        return $node;
    }

    /**
     * @param  list<string>  $rules
     * @return array<string, mixed>
     */
    public function fieldSchema(array $rules): array
    {
        $schema = [];
        $type = null;
        $bounds = [];
        $keyed = false;
        foreach ($rules as $rule) {
            [$name, $argument] = array_pad(explode(':', $rule, 2), 2, null);
            $arguments = $argument === null ? [] : str_getcsv($argument, ',', '"', '');
            match ($name) {
                'string', 'alpha', 'alpha_dash', 'alpha_num', 'regex', 'current_password' => $type ??= 'string',
                'integer', 'digits_between' => $type = 'integer',
                'numeric', 'decimal' => $type ??= 'number',
                'boolean', 'accepted', 'declined' => $type = 'boolean',
                'array' => [$type, $keyed] = ['array', true],
                'list' => $type = 'array',
                'email' => [$type, $schema['format']] = ['string', 'email'],
                'url', 'active_url' => [$type, $schema['format']] = ['string', 'uri'],
                'uuid' => [$type, $schema['format']] = ['string', 'uuid'],
                'ip' => $type = 'string',
                'ipv4' => [$type, $schema['format']] = ['string', 'ipv4'],
                'ipv6' => [$type, $schema['format']] = ['string', 'ipv6'],
                'date', 'date_format' => [$type, $schema['format']] = ['string', 'date-time'],
                'timezone' => $type = 'string',
                'json' => $type = 'string',
                'password' => [$type, $schema['format']] = ['string', 'password'],
                'nullable' => $schema['nullable'] = true,
                'in' => $schema['enum'] = $arguments,
                'max' => $bounds['max'] = $arguments[0] ?? null,
                'min' => $bounds['min'] = $arguments[0] ?? null,
                'size' => $bounds['min'] = $bounds['max'] = $arguments[0] ?? null,
                'between' => [$bounds['min'], $bounds['max']] = array_pad($arguments, 2, null),
                'confirmed' => $schema['description'] = 'Send the same value again as the field name followed by `_confirmation`.',
                'distinct' => $schema['uniqueItems'] = true,
                'map' => $schema['map'] = true,
                'description' => $schema['description'] = $argument,
                default => null,
            };
        }
        if ($type === null && isset($schema['enum'])) {
            $type = 'string';
        }
        if ($type !== null) {
            $schema['type'] = $type;
        }
        if (isset($schema['enum']) && $type === 'integer') {
            $schema['enum'] = array_map('intval', $schema['enum']);
        }
        foreach (['min', 'max'] as $bound) {
            if (! is_numeric($bounds[$bound] ?? null)) {
                continue;
            }
            $value = $bounds[$bound] + 0;
            $key = match ($type) {
                'string' => $bound === 'min' ? 'minLength' : 'maxLength',
                'array' => $bound === 'min' ? 'minItems' : 'maxItems',
                'integer', 'number' => $bound === 'min' ? 'minimum' : 'maximum',
                default => null,
            };
            if ($key !== null) {
                $schema[$key] = $value;
            }
        }
        // Laravel's array rule also accepts a JSON object, so the contract allows both.
        if ($keyed && $type === 'array') {
            $schema['type'] = ['array', 'object'];
        }
        if (($schema['nullable'] ?? false) === true) {
            unset($schema['nullable']);
            if (isset($schema['type'])) {
                $schema['type'] = [...(array) $schema['type'], 'null'];
            }
            if (isset($schema['enum'])) {
                $schema['enum'][] = null;
            }
        }

        return $schema;
    }

    /** @param  list<string>  $rules */
    public function isRequired(array $rules): bool
    {
        return in_array('required', $rules, true) || in_array('present', $rules, true) || in_array('accepted', $rules, true);
    }

    /** @return array{reflection: ReflectionMethod, node: Stmt\ClassMethod, class: string}|null */
    private function actionMethod(Route $route): ?array
    {
        $action = $route->getActionName();
        if (! str_contains($action, '@') && class_exists($action)) {
            $action .= '@__invoke';
        }
        if (! str_contains($action, '@')) {
            return null;
        }
        [$class, $name] = explode('@', $action, 2);
        if (! class_exists($class) || ! method_exists($class, $name)) {
            return null;
        }
        $node = $this->methodNode($class, $name);

        return $node === null ? null : ['reflection' => new ReflectionMethod($class, $name), 'node' => $node, 'class' => $class];
    }

    private function methodNode(string $class, string $name): ?Stmt\ClassMethod
    {
        $reflection = new ReflectionMethod($class, $name);
        $file = $reflection->getFileName();
        $declaring = $reflection->getDeclaringClass()->getName();
        if ($file === false || ! str_starts_with($file, app_path())) {
            return null;
        }
        foreach ($this->finder->findInstanceOf($this->parse($file), Stmt\Class_::class) as $node) {
            if ($node->namespacedName?->toString() === $declaring) {
                return $node->getMethod($name);
            }
        }

        return null;
    }

    /** @return array<Node> */
    private function parse(string $file): array
    {
        if (! isset($this->files[$file])) {
            $statements = (new ParserFactory)->createForNewestSupportedVersion()->parse((string) file_get_contents($file)) ?? [];
            $traverser = new NodeTraverser(new NameResolver);
            $this->files[$file] = $traverser->traverse($statements);
        }

        return $this->files[$file];
    }

    /** @return array<string, list<string>> the rules a method returns, with the ones declared on it */
    private function rulesOfMethod(string $class, string $name): array
    {
        $node = method_exists($class, $name) ? $this->methodNode($class, $name) : null;
        if ($node === null) {
            return [];
        }
        $reflection = new ReflectionMethod($class, $name);
        $declaring = $reflection->getDeclaringClass()->getName();
        $rules = $this->within(['node' => $node, 'lexical' => $declaring, 'concrete' => $class, 'requests' => [], 'inputs' => [], 'nulls' => [], 'types' => []], function () use ($node, $declaring): array {
            foreach ($this->finder->findInstanceOf($node, Stmt\Return_::class) as $return) {
                if ($return->expr !== null && ($rules = $this->rulesArgument($return->expr, $node, $declaring)) !== []) {
                    return $rules;
                }
            }

            return [];
        });

        return $this->withDeclared($reflection, $rules);
    }

    /** @param  array<string, mixed>  $scope */
    private function within(array $scope, \Closure $read): mixed
    {
        [$before, $this->scope] = [$this->scope, $scope];
        try {
            return $read();
        } finally {
            $this->scope = $before;
        }
    }

    /**
     * @param  array{reflection: ReflectionMethod, node: Stmt\ClassMethod, class: string}  $method
     * @return array<string, mixed>
     */
    private function actionScope(array $method): array
    {
        $requests = [];
        foreach ($method['reflection']->getParameters() as $parameter) {
            $type = $parameter->getType();
            if ($type instanceof \ReflectionNamedType && ! $type->isBuiltin() && is_a($type->getName(), Request::class, true)) {
                $requests[] = $parameter->getName();
            }
        }

        return ['node' => $method['node'], 'lexical' => $method['reflection']->getDeclaringClass()->getName(), 'concrete' => $method['class'], 'requests' => $requests,
            'inputs' => [], 'nulls' => [], 'types' => $this->parameterTypes($method['reflection'])];
    }

    /** @return array<string, string> */
    private function parameterTypes(ReflectionMethod $method): array
    {
        $types = [];
        foreach ($method->getParameters() as $parameter) {
            $type = $parameter->getType();
            if ($type instanceof \ReflectionNamedType && ! $type->isBuiltin()) {
                $types[$parameter->getName()] = $type->getName();
            }
        }

        return $types;
    }

    /**
     * Rules from `$request->validate([...])` and `Validator::make($input, [...])` in a method, in the App methods it hands its input to,
     * and in the ones declared with RequestFields.
     *
     * @param  array<string, mixed>  $scope
     * @return array<string, list<string>>
     */
    private function methodRules(ReflectionMethod $method, array $scope, int $depth): array
    {
        $rules = $this->within($scope, function () use ($scope, $depth): array {
            $rules = [];
            foreach ($this->finder->find($scope['node'], fn (Node $node): bool => $node instanceof Expr\MethodCall || $node instanceof Expr\StaticCall) as $call) {
                if (! $call instanceof Expr\MethodCall && ! $call instanceof Expr\StaticCall) {
                    continue;
                }
                $name = $call->name instanceof Node\Identifier ? $call->name->toString() : null;
                if ($call instanceof Expr\MethodCall && $name === 'validate' && isset($call->args[0]) && ! $this->isThis($call->var)) {
                    $rules += $this->rulesArgument($call->args[0]->value, $scope['node'], $scope['lexical']);
                } elseif ($call instanceof Expr\StaticCall && $name === 'make' && $call->class instanceof Node\Name && isset($call->args[1])
                    && $this->className($call->class, $scope['lexical']) === Validator::class) {
                    $rules += $this->rulesArgument($call->args[1]->value, $scope['node'], $scope['lexical']);
                } elseif ($depth < self::MAXIMUM_DEPTH && ($target = $this->target($call, $scope)) !== null
                    && ($this->handsOverInput($call, $scope) || $depth === 0 && $name === 'validate' && ! $this->givesEachEntry($call, $scope['node']))) {
                    $rules += $this->methodRules($target, $this->calledScope($call, $target, $scope), $depth + 1);
                }
            }

            return $rules;
        });

        return $this->withDeclared($method, $rules);
    }

    /**
     * @param  array<string, list<string>>  $rules
     * @return array<string, list<string>>
     */
    private function withDeclared(ReflectionMethod $method, array $rules): array
    {
        foreach ($method->getAttributes(RequestFields::class) as $attribute) {
            $declared = $attribute->newInstance();
            if ($declared->partial) {
                foreach ($rules as $field => $list) {
                    $rules[$field] = str_contains($field, '.') ? $list : array_values(array_diff($list, ['required', 'present']));
                }
            }
            $rules = array_replace($rules, array_map(fn (array $list): array => array_map(
                fn (string|array $rule): string => is_array($rule) ? $this->inRule(array_is_list($rule) ? $rule : array_keys($rule)) : $rule, $list), $declared->rules));
        }

        return $rules;
    }

    /** @param  array<array-key, mixed>  $values */
    private function inRule(array $values): string
    {
        return 'in:'.implode(',', array_map(fn ($entry): string => str_contains((string) $entry, ',') ? '"'.$entry.'"' : (string) $entry, $values));
    }

    private function isThis(Expr $expr): bool
    {
        return $expr instanceof Expr\Variable && $expr->name === 'this';
    }

    /**
     * The App method a call runs, when the source says which: on `$this`, a class, a typed parameter, or `app(Name::class)`.
     *
     * @param  array<string, mixed>  $scope
     */
    private function target(Expr\MethodCall|Expr\StaticCall $call, array $scope): ?ReflectionMethod
    {
        if (! $call->name instanceof Node\Identifier) {
            return null;
        }
        $class = match (true) {
            $call instanceof Expr\StaticCall => $call->class instanceof Node\Name ? $this->className($call->class, $scope['lexical']) : null,
            $this->isThis($call->var) => $scope['concrete'],
            $call->var instanceof Expr\Variable && is_string($call->var->name) => $scope['types'][$call->var->name] ?? null,
            $call->var instanceof Expr\FuncCall && $call->var->name instanceof Node\Name && $call->var->name->getLast() === 'app'
                && ($name = $call->var->args[0]->value ?? null) instanceof Expr\ClassConstFetch && $name->class instanceof Node\Name => $this->className($name->class, $scope['lexical']),
            default => null,
        };
        $name = $call->name->toString();

        return $class !== null && str_starts_with($class, 'App\\') && method_exists($class, $name) && $this->methodNode($class, $name) !== null
            ? new ReflectionMethod($class, $name) : null;
    }

    /** @param  array<string, mixed>  $scope */
    private function handsOverInput(Expr\MethodCall|Expr\StaticCall $call, array $scope): bool
    {
        foreach ($call->args as $argument) {
            if ($argument instanceof Node\Arg && $this->carries($argument->value, $scope) !== null) {
                return true;
            }
        }

        return false;
    }

    /** Whether a call gets one entry of a list, such as a rule of an import: its fields are not fields of the request. */
    private function givesEachEntry(Expr\MethodCall|Expr\StaticCall $call, Node $method): bool
    {
        $first = $call->args[0] ?? null;
        $name = $first instanceof Node\Arg && $first->value instanceof Expr\Variable ? $first->value->name : null;

        return $name !== null && $this->finder->findFirst($method, fn (Node $node): bool => ($node instanceof Expr\ArrowFunction || $node instanceof Expr\Closure)
            && array_filter($node->params, fn (Node\Param $parameter): bool => $parameter->var instanceof Expr\Variable && $parameter->var->name === $name) !== []) !== null;
    }

    /**
     * Whether an expression is the request ("request") or all of its input ("input").
     *
     * @param  array<string, mixed>  $scope
     */
    private function carries(Expr $expr, array $scope): ?string
    {
        if ($expr instanceof Expr\Variable) {
            return in_array($expr->name, $scope['requests'], true) ? 'request' : (in_array($expr->name, $scope['inputs'], true) ? 'input' : null);
        }
        if ($expr instanceof Expr\MethodCall && $expr->var instanceof Expr\Variable && in_array($expr->var->name, $scope['requests'], true)) {
            return $expr->args === [] && $expr->name instanceof Node\Identifier && in_array($expr->name->toString(), ['all', 'validated', 'post'], true) ? 'input' : null;
        }
        if ($expr instanceof Expr\Array_) {
            foreach ($expr->items as $item) {
                if ($item?->unpack && $this->carries($item->value, $scope) !== null) {
                    return 'input';
                }
            }

            return null;
        }
        // A helper that completes the input returns it.
        if (($expr instanceof Expr\StaticCall || $expr instanceof Expr\MethodCall && $this->isThis($expr->var)) && $this->handsOverInput($expr, $scope)) {
            return 'input';
        }

        return null;
    }

    /**
     * @param  array<string, mixed>  $scope
     * @return array<string, mixed>
     */
    private function calledScope(Expr\MethodCall|Expr\StaticCall $call, ReflectionMethod $target, array $scope): array
    {
        $called = ['node' => $this->methodNode($target->class, $target->getName()), 'lexical' => $target->class, 'concrete' => $target->class, 'requests' => [], 'inputs' => [],
            'nulls' => [], 'types' => $this->parameterTypes($target)];
        if ($call instanceof Expr\MethodCall && $this->isThis($call->var) || $call instanceof Expr\StaticCall && $call->class instanceof Node\Name && $call->class->toString() === 'parent') {
            $called['concrete'] = $scope['concrete'];
        }
        foreach ($target->getParameters() as $position => $parameter) {
            $value = null;
            foreach ($call->args as $index => $argument) {
                if ($argument instanceof Node\Arg && ($argument->name === null ? $index === $position : $argument->name->toString() === $parameter->getName())) {
                    $value = $argument->value;
                }
            }
            $name = $parameter->getName();
            if ($value === null) {
                if ($parameter->isDefaultValueAvailable() && $parameter->getDefaultValue() === null) {
                    $called['nulls'][$name] = true;
                }

                continue;
            }
            $kind = $this->carries($value, $scope);
            if ($kind !== null) {
                $called[$kind === 'request' ? 'requests' : 'inputs'][] = $name;
            }
            if ($value instanceof Expr\ConstFetch && strtolower($value->name->toString()) === 'null') {
                $called['nulls'][$name] = true;
            } elseif ($value instanceof Expr\Variable && is_string($value->name)) {
                if (isset($scope['nulls'][$value->name])) {
                    $called['nulls'][$name] = $scope['nulls'][$value->name];
                } elseif (isset($scope['types'][$value->name])) {
                    $called['nulls'][$name] = false;
                }
            }
        }

        return $called;
    }

    /** @param  array<string, mixed>  $scope */
    private function scopeReadsInput(array $scope, int $depth): bool
    {
        return $this->finder->findFirst($scope['node'], function (Node $node) use ($scope, $depth): bool {
            if ($node instanceof Expr\FuncCall) {
                return $node->name instanceof Node\Name && $node->name->getLast() === 'request' || $this->handsOverAny($node->args, $scope);
            }
            if ($node instanceof Expr\PropertyFetch || $node instanceof Expr\ArrayDimFetch) {
                return $node->var instanceof Expr\Variable && $this->carries($node->var, $scope) !== null;
            }
            if (! $node instanceof Expr\MethodCall && ! $node instanceof Expr\StaticCall) {
                return false;
            }
            if ($node instanceof Expr\MethodCall && $node->var instanceof Expr\Variable && in_array($node->var->name, $scope['requests'], true)) {
                return ! $node->name instanceof Node\Identifier || ! in_array($node->name->toString(), self::NO_INPUT, true);
            }
            if (! $this->handsOverInput($node, $scope)) {
                return false;
            }
            $target = $this->target($node, $scope);

            return $target === null || $depth >= self::MAXIMUM_DEPTH || $this->scopeReadsInput($this->calledScope($node, $target, $scope), $depth + 1);
        }) !== null;
    }

    /**
     * @param  array<Node\Arg|Node\VariadicPlaceholder>  $arguments
     * @param  array<string, mixed>  $scope
     */
    private function handsOverAny(array $arguments, array $scope): bool
    {
        foreach ($arguments as $argument) {
            if ($argument instanceof Node\Arg && $this->carries($argument->value, $scope) !== null) {
                return true;
            }
        }

        return false;
    }

    /** @return array<string, list<string>> */
    private function rulesArgument(Expr $argument, Node $scope, string $class): array
    {
        if ($argument instanceof Expr\Variable && is_string($argument->name)) {
            foreach ($this->finder->findInstanceOf($scope, Expr\Assign::class) as $assign) {
                if ($assign->var instanceof Expr\Variable && $assign->var->name === $argument->name && $assign->expr instanceof Expr\Array_) {
                    return $this->rulesArray($assign->expr, $class);
                }
            }

            return [];
        }
        // A method that returns the rules, such as CachePolicy::rules().
        if (($argument instanceof Expr\StaticCall || $argument instanceof Expr\MethodCall) && $this->scope !== null
            && ($target = $this->target($argument, $this->scope)) !== null) {
            return $this->rulesOfMethod($target->class, $target->getName());
        }

        return $argument instanceof Expr\Array_ ? $this->rulesArray($argument, $class) : [];
    }

    /** @return array<string, list<string>> */
    private function rulesArray(Expr\Array_ $array, string $class): array
    {
        $rules = [];
        foreach ($array->items as $item) {
            $key = $item?->key === null ? null : $this->evaluate($item->key, $class);
            if (! is_string($key) || $key === '') {
                continue;
            }
            $rules[$key] = $this->ruleList($item->value, $class);
        }

        return $rules;
    }

    /** @return list<string> */
    private function ruleList(Expr $value, string $class): array
    {
        if ($value instanceof Expr\Ternary && $value->if !== null) {
            $condition = $this->condition($value->cond);
            if ($condition !== null) {
                return $this->ruleList($condition ? $value->if : $value->else, $class);
            }
            // The choice is made at run time, so only what both lists say is a claim.
            [$one, $other] = [$this->ruleList($value->if, $class), $this->ruleList($value->else, $class)];
            $both = array_values(array_intersect($one, $other));

            return $this->isRequired($one) && $this->isRequired($other) && ! $this->isRequired($both) ? ['present', ...$both] : $both;
        }
        $parts = $value instanceof Expr\Array_ ? array_map(fn ($part) => $part?->value, $value->items) : [$value];
        $list = [];
        foreach (array_filter($parts) as $part) {
            if ($part instanceof Expr\StaticCall && $part->class instanceof Node\Name && $part->name instanceof Node\Identifier) {
                $target = $this->className($part->class, $class);
                $method = $part->name->toString();
                if ($target === Rule::class && $method === 'in' && isset($part->args[0])) {
                    $values = $this->evaluate($part->args[0]->value, $class);
                    if (is_array($values)) {
                        $list[] = $this->inRule($values);
                    }
                } elseif ($target === Rule::class && $method === 'enum' && isset($part->args[0])) {
                    array_push($list, ...$this->enumRule($part->args[0]->value, $class));
                } elseif ($target === Password::class) {
                    $list[] = 'password';
                }

                continue;
            }
            if ($part instanceof Expr\New_ && $part->class instanceof Node\Name && $part->class->toString() === Enum::class && isset($part->args[0])) {
                array_push($list, ...$this->enumRule($part->args[0]->value, $class));

                continue;
            }
            $evaluated = $this->evaluate($part, $class);
            if (is_string($evaluated)) {
                // A pattern may hold a |, and Laravel only splits a rule that is not in a list.
                array_push($list, ...($value instanceof Expr\Array_ ? [$evaluated] : explode('|', $evaluated)));
            }
        }

        return array_values(array_filter($list, fn (string $rule): bool => $rule !== ''));
    }

    /** @return list<string> */
    private function enumRule(Expr $name, string $class): array
    {
        $enum = $name instanceof Expr\ClassConstFetch && $name->class instanceof Node\Name ? $this->className($name->class, $class) : null;

        return $enum !== null && is_subclass_of($enum, \BackedEnum::class) ? [$this->inRule(array_map(fn (\BackedEnum $case) => $case->value, $enum::cases()))] : [];
    }

    /** Whether a condition on a parameter that is null or given in this call holds; null when it is decided at run time. */
    private function condition(Expr $condition): ?bool
    {
        $isNull = function (Expr $expr): ?bool {
            $null = $expr instanceof Expr\Variable && is_string($expr->name) ? $this->scope['nulls'][$expr->name] ?? null : null;

            return $null;
        };
        if ($condition instanceof Expr\BinaryOp\Identical || $condition instanceof Expr\BinaryOp\NotIdentical) {
            $literal = $condition->right instanceof Expr\ConstFetch && strtolower($condition->right->name->toString()) === 'null';
            $null = $literal ? $isNull($condition->left) : null;

            return $null === null ? null : ($condition instanceof Expr\BinaryOp\Identical ? $null : ! $null);
        }
        if ($condition instanceof Expr\BooleanNot) {
            $value = $this->condition($condition->expr);

            return $value === null ? null : ! $value;
        }
        $null = $isNull($condition);

        return $null === null ? null : ! $null;
    }

    private function variableValue(Expr\Variable $variable, string $class): mixed
    {
        if (! is_string($variable->name) || $this->scope === null || in_array($variable->name, $this->resolving, true)) {
            return null;
        }
        $assigned = array_filter($this->finder->findInstanceOf($this->scope['node'], Expr\Assign::class),
            fn (Expr\Assign $assign): bool => $assign->var instanceof Expr\Variable && $assign->var->name === $variable->name);
        if (count($assigned) !== 1) {
            return null;
        }
        $this->resolving[] = $variable->name;
        try {
            return $this->evaluate(array_values($assigned)[0]->expr, $class);
        } finally {
            array_pop($this->resolving);
        }
    }

    /** A literal value, or null when the expression is computed at run time. */
    private function evaluate(Expr $expr, string $class): mixed
    {
        return match (true) {
            $expr instanceof Node\Scalar\String_, $expr instanceof Node\Scalar\Int_, $expr instanceof Node\Scalar\Float_ => $expr->value,
            $expr instanceof Expr\ConstFetch => match (strtolower($expr->name->toString())) {
                'true' => true, 'false' => false, 'null' => null, default => null,
            },
            $expr instanceof Expr\UnaryMinus => is_numeric($value = $this->evaluate($expr->expr, $class)) ? -$value : null,
            $expr instanceof Expr\BinaryOp\Concat => $this->concat($expr, $class),
            $expr instanceof Expr\Array_ => $this->arrayValue($expr, $class),
            $expr instanceof Expr\ClassConstFetch => $this->constantValue($expr, $class),
            $expr instanceof Expr\FuncCall => $this->functionValue($expr, $class),
            $expr instanceof Expr\Variable => $this->variableValue($expr, $class),
            $expr instanceof Expr\Ternary && $expr->if !== null => ($condition = $this->condition($expr->cond)) === null ? null : $this->evaluate($condition ? $expr->if : $expr->else, $class),
            default => null,
        };
    }

    private function concat(Expr\BinaryOp\Concat $expr, string $class): ?string
    {
        $left = $this->evaluate($expr->left, $class);
        $right = $this->evaluate($expr->right, $class);

        return is_scalar($left) && is_scalar($right) ? $left.$right : null;
    }

    /** @return array<array-key, mixed>|null */
    private function arrayValue(Expr\Array_ $expr, string $class): ?array
    {
        $values = [];
        foreach ($expr->items as $item) {
            if ($item === null || $item->unpack) {
                return null;
            }
            $value = $this->evaluate($item->value, $class);
            if ($value === null) {
                return null;
            }
            if ($item->key === null) {
                $values[] = $value;
            } else {
                $key = $this->evaluate($item->key, $class);
                if (! is_int($key) && ! is_string($key)) {
                    return null;
                }
                $values[$key] = $value;
            }
        }

        return $values;
    }

    private function constantValue(Expr\ClassConstFetch $expr, string $class): mixed
    {
        if (! $expr->class instanceof Node\Name || ! $expr->name instanceof Node\Identifier) {
            return null;
        }
        $target = $this->className($expr->class, $class);
        if ($target === null || ! class_exists($target) && ! interface_exists($target)) {
            return null;
        }
        $reflection = new ReflectionClass($target);
        $name = $expr->name->toString();
        if (! $reflection->hasConstant($name)) {
            return null;
        }
        $value = $reflection->getConstant($name);

        return $value instanceof \UnitEnum ? null : $value;
    }

    private function functionValue(Expr\FuncCall $expr, string $class): mixed
    {
        $name = $expr->name instanceof Node\Name ? strtolower($expr->name->getLast()) : null;
        if ($name === null || ! in_array($name, self::ALLOWED_FUNCTIONS, true) || $name === 'array_map') {
            return null;
        }
        $arguments = [];
        foreach ($expr->args as $argument) {
            if (! $argument instanceof Node\Arg || $argument->unpack) {
                return null;
            }
            $value = $this->evaluate($argument->value, $class);
            if ($value === null) {
                return null;
            }
            $arguments[] = $value;
        }

        try {
            return $name(...$arguments);
        } catch (\Throwable) {
            return null;
        }
    }

    private function className(Node\Name $name, string $class): ?string
    {
        $value = $name->toString();
        if (in_array(strtolower($value), ['self', 'static'], true)) {
            return $class;
        }
        if (strtolower($value) === 'parent') {
            return get_parent_class($class) ?: null;
        }

        return $value;
    }

    /** @return array<string, array<string, mixed>> */
    private function resourceFields(string $class): array
    {
        $node = $this->methodNode($class, 'toArray');
        if ($node === null) {
            return [];
        }
        foreach ($this->finder->findInstanceOf($node, Stmt\Return_::class) as $return) {
            if ($return->expr instanceof Expr\Array_) {
                return $this->arrayFields($return->expr);
            }
        }

        return [];
    }

    /** @return array<string, array<string, mixed>> */
    private function arrayFields(Expr\Array_ $array): array
    {
        $fields = [];
        foreach ($array->items as $item) {
            if ($item === null || ! $item->key instanceof Node\Scalar\String_) {
                continue;
            }
            $fields[$item->key->value] = $this->valueSchema($item->value);
        }

        return $fields;
    }

    /** @return array<string, mixed> what an expression in a response shows, when its shape says so */
    private function valueSchema(Expr $value): array
    {
        $call = $value instanceof Expr\NullsafeMethodCall || $value instanceof Expr\MethodCall ? $value : null;
        if ($call !== null && $call->name instanceof Node\Identifier && in_array($call->name->toString(), ['toIso8601String', 'toIso8601ZuluString', 'toAtomString'], true)) {
            return ['type' => $value instanceof Expr\NullsafeMethodCall ? ['string', 'null'] : 'string', 'format' => 'date-time'];
        }

        return match (true) {
            $value instanceof Expr\Array_ => ($fields = $this->arrayFields($value)) === [] ? ['type' => 'array'] : ['type' => 'object', 'properties' => $fields],
            $value instanceof Expr\Cast\Bool_, $value instanceof Expr\BooleanNot, $value instanceof Expr\BinaryOp\Identical,
            $value instanceof Expr\BinaryOp\NotIdentical, $value instanceof Expr\Isset_ => ['type' => 'boolean'],
            $value instanceof Expr\Cast\Int_ => ['type' => 'integer'],
            $value instanceof Expr\Cast\Double => ['type' => 'number'],
            $value instanceof Expr\Cast\String_, $value instanceof Node\Scalar\String_, $value instanceof Node\Scalar\InterpolatedString => ['type' => 'string'],
            $value instanceof Expr\ConstFetch && in_array(strtolower($value->name->toString()), ['true', 'false'], true) => ['type' => 'boolean'],
            default => [],
        };
    }

    /**
     * @param  array<string, mixed>  $schema
     * @return array<string, mixed>
     */
    private function tidy(array $schema): array
    {
        if (isset($schema['properties'])) {
            if ($schema['properties'] === []) {
                unset($schema['properties']);
            } else {
                $schema['properties'] = array_map(fn (array $property): array => $this->tidy($property), $schema['properties']);
            }
        }
        if (isset($schema['items'])) {
            // `distinct` on the items of an array means the array holds no repeats.
            if (isset($schema['items']['uniqueItems'])) {
                $schema['uniqueItems'] = true;
                unset($schema['items']['uniqueItems']);
            }
            $schema['items'] = $this->tidy($schema['items']);
            if ($schema['items'] === []) {
                unset($schema['items']);
            }
        }
        if (isset($schema['required'])) {
            $schema['required'] = array_values(array_unique($schema['required']));
        }

        return $schema;
    }
}
